"""情绪的表达层：把三轴数值翻译成她此刻的样子。

分工：`mood.py` 管数值与记忆，这里管**怎么说**。

两条硬规矩，都是踩过坑之后定下来的：

1. **可以说心里话，但要用日常词。** 「心里有点堵」是人话，「心里压着一股气没处发」
   是病历——后者会被模型原样复读，于是每句话都像在念诊断书。这是「不拟人」的主要
   来源，不是「写了心理」这件事本身。

2. **每轮最多出一条。** 候选做得大是为了选择余地大，不是为了让句子变多。同一时刻给
   三四条，模型会当成要复述的清单——那正是「一句话里塞了七件事」的老毛病。

输出格式是 `（她的内心：……）`：括号是「隐藏状态」的信号（不是要说出来的话），
`名字的内心` 把名字绑成第一人称的潜意识而不是旁白里的第三方。
"""

from __future__ import annotations
from . import state_snapshot as _snap
# 情绪记忆的有效期只有一份（审核 F10）：以前 7 天只写在 mood 的写入侧剪枝里，
# 读取侧（_memory_note）不判时间，「7 天有效期」实际变成「下次再记一笔时才生效」。
from .services.mood import EMOTION_MEMORY_DAYS
# 时间换算只许有一处实现（R5）：这里原来自己 `datetime.fromtimestamp(ts, tz)`，
# 与 clock.local 是同一件事的两份写法——换时区/换城市后各处各算一天。
from .clock import local as _clock_local
import hashlib
import math

from typing import Any, Dict, List, Optional, Tuple

from astrbot.api import logger

# 门槛：情绪要**高于初始值**才出现。初始值读配置（默认 affection 35 / libido 34 /
# aggression 28），门槛压着初始值时，这些话就是常驻背景而不是异常信号。
# 这里以前把 46 / 34 / 28 写死成「初始值」，而面板默认是 35 / 34 / 28——注释和代码
# 说的不是同一个数（审核 注入生成 P-10）。默认值现在只有 state_snapshot 一份。
SHIFT_HIGH = 9.0
SHIFT_LOW = -7.0
AGGRESSION_UP = 7.0
# 亲近欲的门槛必须**比基线高**多少，而不是绝对值：初始亲近欲就是 34，
# 拿绝对值 8 当门槛等于「永远满足」。
LIBIDO_UP = 8.0
CARE_CLOSE = 0.62

# 情绪记忆的门槛：单次不算（那叫记仇），重复且近期才算（那叫在意）。
# v2.27.8（B4）：只按「同一天里 ≥2 次」判定——单次负向不再立刻亮「窝火」。
GRUDGE_SAME_DAY = 2

# 注意：调用点一律写 `getattr(self, "_core", None)`，不要直接 `self._core`。
# 这几个方法只依赖 `core.config`，而测试会用 `EmotionLayer.__new__` 直接构造对象来
# 单独验纯函数（不跑 __init__，也就没有 _core）；直接取属性会 AttributeError。
def _seed_affection(core: Any) -> float:
    return _snap.affection_default(getattr(core, "config", None))


def _seed_libido(core: Any) -> float:
    return _snap.libido_default(getattr(core, "config", None))


def _seed_aggression(core: Any) -> float:
    return _snap.aggression_default(getattr(core, "config", None))


def _num(value: Any, default: float = 0.0) -> float:
    """取值：拿不到或不是有限数（NaN/±Inf）就退回默认值。

    NaN 必须挡在这里而不是放行：`nan >= 阈值` 全是假，于是「该亮的情绪不亮」；
    更糟的是**该过期的不过期**——`_cooling_line` 里 `now >= nan` 为假，冷静期
    会永远挂着，她的每一轮都只剩「还在为那件事烦着」。inf 同理。
    """
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _pick(texts: Tuple[str, ...], index: int) -> str:
    return texts[max(0, index) % len(texts)]


class EmotionLayer:
    """按维度产出候选，带显著度，最后由调用方取最高的那一条。"""

    def __init__(self, core: Any) -> None:
        self._core = core

    # ------------------------------------------------------------------

    def _today_events(self, user_id: str) -> Tuple[int, int]:
        """今天正/负向波动各几次。返回 (正, 负)。"""
        try:
            today = self._core.clock.today_str()
            entries = self._core.mood.logs(user_id, limit=60)
        except Exception:
            return 0, 0
        ups = downs = 0
        for entry in entries or []:
            # 损坏的 state 里可能混进非字典条目。没有这条守卫的话 `entry.get` 抛
            # AttributeError，冒到 `prompt_builder._emotion_line` 的宽 except 被吞，
            # 于是这个用户的整句「内心」**永久消失**——而且不会有人发现。
            if not isinstance(entry, dict):
                continue
            if not str(entry.get("time", "")).startswith(today):
                continue
            # **逐轴判正负**：攻击性这一轴的词面与情感是反的——「攻击性上升」是她更生气
            # （负向），「攻击性下降」是气消了（正向）。原来按「上升/下降」字符串猜：
            # 一条发怒被读成心情好；而甜话把攻击性压下来的那 0.3 分又被读成负向，
            # 于是 `_attitude` 会在**好好聊了一天**之后说「上回那句话到现在都还窝火」。
            # 日志喂饱之后（v2.28.9 修掉饿死后）这一点尤其致命。
            for segment in str(entry.get("event", "")).split("，"):
                rising = "上升" in segment
                falling = "下降" in segment
                if not rising and not falling:
                    continue
                good = falling if "攻击性" in segment else rising
                if good:
                    ups += 1
                else:
                    downs += 1
        return ups, downs

    # ------------------------------------------------------------------
    # 五个维度
    # ------------------------------------------------------------------

    def _day_tone(self, user_id: str, index: int) -> Tuple[float, str]:
        """今天的底色。按当天的波动次数算，所以一天之内不翻来覆去。

        「一会儿好一会儿不好」要求正负各 ≥2 次（v2.27.2）：原来各 1 次就亮，
        而日志阈值只有 2 分、单条消息都能触发——一句玩笑话加一句抱怨，
        当天底色就变成「说不上来」。正负各两次以上，才真是反复的一天。
        （v2.28.9 起日志按同一自然日的累计幅度触发，不再被单条阈值饿死；
        正负的判定见 `_today_events`——「攻击性上升」算负向。）
        """
        ups, downs = self._today_events(user_id)
        if downs >= 2 and ups == 0:
            return 0.86, _pick(("今天一整天都不太顺", "今天整个人蔫蔫的"), index)
        if downs == 1 and ups == 0:
            return 0.62, _pick(("今天有点闷", "今天心里堵得慌"), index)
        if downs >= 2 and ups >= 2:
            return 0.55, _pick(("今天一会儿好一会儿不好", "今天这心情说不上来"), index)
        # 单次互有：不出「说不上来」，用轻量版的当天基调。
        if downs >= 1 and ups >= 1:
            return 0.45, _pick(("今天有点起有落", "今天平平常常"), index)
        if ups >= 2:
            return 0.80, _pick(("今天心情不错", "今天挺来劲的"), index)
        if ups == 1:
            return 0.50, _pick(("今天心情还行", "今天挺轻松的"), index)
        return 0.0, ""

    def _now_mood(self, profile: Dict[str, Any], index: int) -> Tuple[float, str]:
        """此刻的心气。三轴相对基线动了多少。"""
        aff = _num(profile.get("affection"), _seed_affection(getattr(self, "_core", None)))
        base_aff = _num(profile.get("base_affection"), aff)
        libido = _num(profile.get("libido"), _seed_libido(getattr(self, "_core", None)))
        base_lib = _num(profile.get("base_libido"), libido)
        aggr = _num(profile.get("aggression"), _seed_aggression(getattr(self, "_core", None)))
        base_aggr = _num(profile.get("base_aggression"), aggr)
        eager = libido - base_lib >= LIBIDO_UP

        # 这一组**不带主语**：bracket 会补上「她的内心：」，带了主语就成了
        # 「（她的内心：她心里有点堵。）」——同一个主语说两遍。
        grudge = aggr - base_aggr >= AGGRESSION_UP
        if grudge and eager:
            return 0.90, _pick(("心里两个念头拧着", "又气又放不下"), index)
        if grudge:
            return 0.88, _pick(("心里有点堵", "有点不想搭理你"), index)
        if aff - base_aff >= SHIFT_HIGH:
            return 0.72, _pick(("心里有点软", "现在看什么都顺眼"), index)
        if aff - base_aff <= SHIFT_LOW:      # 跌了 SHIFT_LOW 分以上
            return 0.70, _pick(("心里空落落的", "有点提不起劲"), index)
        if libido - base_lib >= LIBIDO_UP * 2:
            return 0.60, _pick(("心里老想着你", "总在琢磨你的事"), index)
        return 0.0, ""

    def _attitude(self, profile: Dict[str, Any], user_id: str, index: int) -> Tuple[float, str]:
        """对你的态度。含「记着上次那件事」这一类。"""
        ups, downs = self._today_events(user_id)
        aff = _num(profile.get("affection"), _seed_affection(getattr(self, "_core", None)))
        base_aff = _num(profile.get("base_affection"), aff)
        aggr = _num(profile.get("aggression"), _seed_aggression(getattr(self, "_core", None)))
        base_aggr = _num(profile.get("base_aggression"), aggr)

        if downs >= GRUDGE_SAME_DAY:
            return 0.92, _pick(("上回那句话到现在都还窝火", "上次那事我还记着"), index)
        if aggr - base_aggr >= AGGRESSION_UP:
            return 0.85, _pick(("今天不太想搭理你", "今天说话不太想接"), index)
        if aff - base_aff >= SHIFT_HIGH * 1.5:
            return 0.78, _pick(("今天你说什么我都愿意听", "今天特别想跟你待着"), index)
        if base_aff - aff >= abs(SHIFT_LOW) * 1.5:   # 跌幅够大才算生疏
            return 0.76, _pick(("今天跟你说话有点生分", "今天有点想躲着你"), index)
        if ups >= 2:
            return 0.62, _pick(("今天你做什么我都觉得挺好", "今天挺想跟你聊两句"), index)
        return 0.0, ""

    def _intimacy(self, interest: Dict[str, Any], profile: Dict[str, Any], index: int) -> Tuple[float, str]:
        """她愿意说多少。关系亲密度 × 当天基调。

        ## 没有信号就**不出声**，不要拿填充句占位（v2.27.42）

        原来最后一条兜底返回「今天跟平时一样」/「今天跟你说话挺正常的」，分数 0.45。
        它的本意是「没什么特别」，但它在提示词里长得和别的情绪一模一样：

            她被心里的事缠着       ← 真信号
            今天跟你说话挺正常的   ← 填充句

        模型分不出这两种。它读到后者，就会把它当成「她此刻的内心」照演——于是每一轮
        都有一句毫无来由的情绪陈述，角色扮演时最容易演化成「毫无来由的亲密/关心」，
        用户的原话是「情绪参考过于虚假，导致角色扮演类模型会虚假互动」。

        更糟的是它对**从没说过话的人**也这么写：`interest` 缺 `care` 时按 0.5 兜底，
        一路掉进最后那条，于是 `turn_count=0` 的用户也会看到「今天跟你说话挺正常的」
        ——一句关于不存在对话的评价。

        现在只在**真有可读信号**时出这一维：care 明确高/低；读不到 care 就不猜。
        """
        try:
            care = float(interest.get("care"))
        except (TypeError, ValueError):
            return 0.0, ""
        aff = _num(profile.get("affection"), _seed_affection(getattr(self, "_core", None)))
        base_aff = _num(profile.get("base_affection"), aff)
        aggr = _num(profile.get("aggression"), _seed_aggression(getattr(self, "_core", None)))
        base_aggr = _num(profile.get("base_aggression"), aggr)
        upset = (aggr - base_aggr >= AGGRESSION_UP) or (aff - base_aff <= SHIFT_LOW)

        if care >= CARE_CLOSE and not upset:
            return 0.66, _pick(("愿意多说两句", "愿意说点私人的"), index)
        if care >= CARE_CLOSE and upset:
            return 0.68, _pick(("不太想多说", "今天不太想说真心话"), index)
        if care < 0.25:
            return 0.55, _pick(("跟你还有点距离", "不太愿意提私事"), index)
        return 0.0, ""

    def _willingness(self, agency: Dict[str, Any], index: int) -> Tuple[float, str]:
        """主动性：她想不想开话头。"""
        try:
            value = _num(agency.get("initiative"), 0.0)
        except Exception:
            return 0.0, ""
        if value >= 0.70:
            return 0.68, _pick(("这会儿挺想说点什么", "话匣子是开着的"), index)
        if value >= 0.45:
            return 0.52, _pick(("有点想说话", "这会儿有话想说"), index)
        if value > 0.0:
            return 0.40, _pick(("不太想开话头", "这会儿没什么特别想说的"), index)
        return 0.0, ""

    def _cycle_phase(self) -> int:
        """当前生理周期阶段（0 月经 / 4 排卵）。读不到按 -1（不调制）。"""
        try:
            day = int(self._core._scope.get_self("current_cycle_day", 1) or 1)
            return int(self._core.config.cycle_phase_index(day))
        except Exception:
            return -1

    def _extra_moods(self, profile: Dict[str, Any], index: int) -> List[Tuple[float, str]]:
        """C1 新增维度：委屈 / 害羞 / 吃醋 / 烦 / 开心；C4 生理周期参与。

        显著度刻意压在既有五维之下——它们是「没什么大事、但心里有点东西」的底色，
        不该盖过「被惹了」「很在意你」这些更重的信号。
        """
        aff = _num(profile.get("affection"), _seed_affection(getattr(self, "_core", None)))
        base_aff = _num(profile.get("base_affection"), aff)
        libido = _num(profile.get("libido"), _seed_libido(getattr(self, "_core", None)))
        base_lib = _num(profile.get("base_libido"), libido)
        aggr = _num(profile.get("aggression"), _seed_aggression(getattr(self, "_core", None)))
        base_aggr = _num(profile.get("base_aggression"), aggr)
        d_aff = aff - base_aff
        d_lib = libido - base_lib
        d_aggr = aggr - base_aggr
        phase = self._cycle_phase()
        try:
            energy_val = float(self._core.energy.energy)
        except Exception:
            energy_val = 60.0
        tired = energy_val < 35.0
        out: List[Tuple[float, str]] = []
        # 烦：生理期（阶段 0）或精力见底
        if phase == 0 or tired:
            out.append((0.60, _pick(("今天有点烦", "今天没什么耐心"), index)))
        # 委屈：被惹了、但好感也掉了——不是发火，是心里发酸
        if d_aggr >= AGGRESSION_UP and d_aff <= SHIFT_LOW:
            out.append((0.67, _pick(("心里有点委屈", "鼻子有点酸"), index)))
        # 害羞：亲近欲涨了、关系还没热到可以直说
        if d_lib >= LIBIDO_UP and d_aff < SHIFT_HIGH:
            out.append((0.59, _pick(("有点不好意思", "不太敢看你"), index)))
        # 吃醋：亲近欲高、对方却冷了——酸
        if d_lib >= LIBIDO_UP and d_aff <= SHIFT_LOW:
            out.append((0.62, _pick(("心里有点酸", "有点不是滋味"), index)))
        # 开心：好感明显高于基线 + 精力足（排卵期更亮一点）
        if d_aff >= SHIFT_HIGH and not tired:
            out.append((0.73 if phase == 4 else 0.71, _pick(("今天挺开心", "心里挺敞亮"), index)))
        # E1（v2.27.11）再加四维：疲倦 / 兴奋 / 心虚 / 期待。
        # 显著度压得低一些，只在上面几个更重的信号都不亮时才露头。
        if energy_val < 30.0:
            out.append((0.55, _pick(("有点乏，提不起劲", "整个人蔫蔫的"), index)))
        elif energy_val >= 85.0:
            out.append((0.54, _pick(("今天精神头很足", "这会儿浑身是劲"), index)))
        if d_aggr >= AGGRESSION_UP and d_aff >= 0:
            out.append((0.56, _pick(("心里有点虚", "有点不太自在"), index)))
        if d_lib >= LIBIDO_UP * 2:
            out.append((0.57, _pick(("心里有点期待", "有点按捺不住"), index)))
        # E4：关系里程碑——最近刚往上跨了一档，给一句淡淡的（不报数字、不像宣告）。
        try:
            rose = float(profile.get("stage_rose_at", 0.0) or 0.0)
            if rose > 0 and (self._core.now_epoch() - rose) < 6 * 3600.0:
                out.append((0.52, _pick(("今天好像跟TA更近了一点", "有点不一样的感觉"), index)))
        except Exception:
            pass
        # M2：认识 TA 的纪念日（周年 / 整百天）——同样只给一句淡淡的，不报天数。
        try:
            sig, line = self._anniversary_line(profile, index)
            if line:
                out.append((sig, line))
        except Exception:
            pass
        return out

    def _anniversary_line(self, profile: Dict[str, Any], index: int) -> Tuple[float, str]:
        """M2：认识 TA 的纪念日（周年 / 整百天）。

        天数**不进上下文**——把「认识 400 天」递进去，她会拿去念一句「我们认识这么久了」，
        那是聊天里最没劲的一句话（与「认识多久不进上下文」同一条规矩）。这里只说
        「今天这个日子她记着」，要不要开口、怎么开口由她自己定。
        """
        try:
            first = float(profile.get("first_met", 0.0) or 0.0)
            now_epoch = float(self._core.now_epoch())
            tz = self._core.clock.now().tzinfo
        except Exception:
            return 0.0, ""
        if first <= 0 or now_epoch <= first:
            return 0.0, ""
        try:
            met = _clock_local(first, tz)
            today = _clock_local(now_epoch, tz)
        except Exception:
            return 0.0, ""
        years = today.year - met.year
        if years >= 1 and (today.month, today.day) == (met.month, met.day):
            return 0.53, _pick(("今天这个日子她一直记着", "今天对她来说有点特别"), index)
        days = (today.date() - met.date()).days
        if days in (100, 200, 300, 500, 1000, 1500, 2000):
            return 0.52, _pick(("今天好像是个该记着的日子", "今天心里有点说不清的在意"), index)
        return 0.0, ""

    def _memory_note(self, user_id: str, index: int) -> Tuple[float, str]:
        """C3 长期情绪记忆（7 天）：记仇 + 记好。看**最近一笔**是什么。"""
        try:
            record = self._core.mood.profile(user_id) or {}
        except Exception:
            return 0.0, ""
        led = record.get("emotion_memory")
        if not isinstance(led, list) or not led:
            return 0.0, ""
        last = led[-1] if isinstance(led[-1], dict) else {}
        # 读取侧也要判有效期（审核 F10）：写入侧 `mood._note_emotion_memory` 只在
        # 「又记了一笔」时剪枝，而正常使用里 8–30 天没有一笔 ±1.5 的情绪事件很常见
        # ——那段时间 led[-1] 一直是旧的那笔，注入句照旧说「前几天那件事我还记着」，
        # 把一个月前的事说成前几天。TTL 只在一个方向生效，读到的就不是「还新鲜的」，
        # 而是「最后写进去的」。
        try:
            stamp = float(last.get("t", 0.0) or 0.0)
            now = float(self._core.now_epoch())
        except (TypeError, ValueError):
            return 0.0, ""
        if not math.isfinite(now) or stamp <= 0 or now - stamp > EMOTION_MEMORY_DAYS * 86400.0:
            return 0.0, ""
        kind = str(last.get("k") or "")
        level = str(last.get("lvl") or "light")
        # M3：分轻重——重的是「那件事还堵着」，轻的是「有点小别扭/记着你的好」。
        if kind == "grudge":
            if level == "heavy":
                return 0.63, _pick(("前几天那件事我还记着", "有些事没那么容易过去"), index)
            return 0.55, _pick(("心里还有点小别扭", "有点小疙瘩"), index)
        if kind == "kindness":
            if level == "heavy":
                return 0.56, _pick(("你对我的好我记着", "一直记着你的好"), index)
            return 0.50, _pick(("记着你的好", "这点好我记着"), index)
        return 0.0, ""

    def _cooling_line(self, user_id: str) -> Optional[Tuple[float, str]]:
        """D 冷静期：她带着情绪冷着，直接返回、不参与竞争。

        句子一律由 `mood.cooling_line(record, inner=True)` 渲染（审核 F1/F2）：模板只有
        一份，所以「还在为你刚才说的话的事」这种二次拼装不会再出现；inner 通道只给
        感受、不给祈使句，所以「先别理他」不会混进她的内心独白。
        """
        try:
            record = self._core.mood.profile(user_id) or {}
            # 非有限数当「没有冷静期」，不能当「还在冷静」：`now >= nan` 为假，
            # 一个坏掉的 cool_until 会让她**永远**冷着（这一条又是直接返回、
            # 盖掉所有别的情绪），比不显示冷静期糟得多。
            until = _num(record.get("cool_until"), 0.0)
            now = float(self._core.now_epoch())
        except Exception:
            return None
        if not math.isfinite(now):
            # 「此刻」不可信就不出这一条：它是直接返回、盖掉所有别的情绪的，
            # 拿不准的时候不该由它独占。
            return None
        if until <= 0 or now >= until:
            return None
        try:
            text = self._core.mood.cooling_line(record, inner=True)
        except Exception:
            return None
        if not text:
            return None
        return 0.95, text

    # ------------------------------------------------------------------

    def candidate(
        self,
        user_id: str,
        *,
        interest: Dict[str, Any],
        agency: Dict[str, Any],
        is_group: bool = False,
        persona_prompt: str = "",
    ) -> Tuple[float, str]:
        """五个维度竞争，返回显著度最高的那一条。`(0.0, "")` = 此刻没什么特别情绪。"""
        score, text, _kind = self.candidate_with_kind(
            user_id, interest=interest, agency=agency,
            is_group=is_group, persona_prompt=persona_prompt,
        )
        return score, text

    def candidate_with_kind(
        self,
        user_id: str,
        *,
        interest: Dict[str, Any],
        agency: Dict[str, Any],
        is_group: bool = False,
        persona_prompt: str = "",
        asleep: bool = False,
    ) -> Tuple[float, str, str]:
        """同 candidate，多返回一个来源标记："emotion" / "cooling" / 空串。

        prompt_builder._emotion_line 要对「逐轮重复的同一句」去重（线上实测：
        同一句情绪话连续 8 轮被照抄成「心里窝火」模板）。冷静期那句不能去重——
        cool_until 是一个会过期的状态，被 10 分钟去重压掉就会出现「她还在生气，
        但注入里一句都不提」的空窗。所以这种来源单独标记，只有普通情绪句参与逐字去重。

        asleep=True 时去掉「主动性」这一维：睡着的人不会「有点想说话」。
        同一轮里睡眠状态句已经写着「正睡着」，再来一句「她内心：有点想说话」，
        模型只能把两条互斥的事实二选一——实测它选了后者，照着「想说话」的口气回话。
        心情（心气/态度/记忆）照样保留：半夜被吵醒时她仍然可能是窝火或心软的。
        """

        try:
            profile = self._core.mood.profile(user_id) or {}
        except Exception:
            return 0.0, "", ""
        if not profile:
            return 0.0, "", ""
        # 抽签种子必须「**一天内稳定、跨天轮换**」——这正是 `wording.pick` 那条规矩。
        #
        # 两版都错过：
        #   · `abs(hash(str(user_id))) % 3`——Python 的字符串 hash 每个进程都加随机盐，
        #     同一个用户**每次重启**就换一个维度。（这也是最早显现出随机测试失败的原因。）
        #   · 改成 blake2b 但种子只有 role+uid——跨进程稳了，却**一辈子只抽一种措辞**：
        #     实测同一个用户连跑 6 天，六天全是「有点想说话」。一个人不会永远心里只说一句。
        #
        # 加上今天：同一天内反复渲染不换（模型看到的是同一句感受，不是两件事），
        # 过了零点换一个（不会磨成口头禅）。`wording.pick` 早就这么干了。
        #
        # 另外 `role_id` 必须走 `self._core.role_id`：`candidate()` 的参数里**没有**
        # 它，直接引用会抛 NameError，被 `_emotion_line` 的 except 吞掉 → 整句情绪消失。踩过。
        try:
            role = str(getattr(self._core, "role_id", "") or "")
        except Exception:
            role = ""
        try:
            today = str(self._core.clock.today_str() or "")
        except Exception:
            today = ""
        raw = f"emotion:{role}:{user_id}:{today}".encode("utf-8")
        index = int.from_bytes(hashlib.blake2b(raw, digest_size=8).digest(), "big") % 3

        pools: List[Tuple[float, str]] = [
            self._day_tone(user_id, index),
            self._now_mood(profile, index),
            self._attitude(profile, user_id, index),
            self._intimacy(interest or {}, profile, index),
        ]
        # 主动性只在醒着时成立：睡着的人不「想开话头」（见 docstring 的 asleep 段）。
        if not asleep:
            pools.append(self._willingness(agency or {}, index))
        pools.extend(self._extra_moods(profile, index))
        note = self._memory_note(user_id, index)
        if note[1]:
            pools.append(note)
        # 冷静期优先于一切：她正在气头上，别的情绪都让位。
        cool = self._cooling_line(user_id)
        if cool is not None:
            # 来源标 "cooling"：它会过期，不能被 _emotion_line 的逐字去重压掉。
            return cool[0], cool[1], "cooling"

        best = (0.0, "")
        for score, text in pools:
            if text and score > best[0]:
                best = (score, text)
        return best[0], best[1], "emotion"


def bracket(text: str) -> str:
    """把一句话标成「她私下的内心状态」。

    不用括号——括号会给模型示范「（动作）台词」这种排版。改成一句带标签的普通
    陈述「她内心：…」，既还是「她的内心」，又不再示范排版。
    """
    body = str(text or "").strip()
    if not body:
        return ""
    if body.startswith("她内心："):
        return body
    return f"她内心：{body}"

