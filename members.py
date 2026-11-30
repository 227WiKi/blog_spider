"""Canonical member names and member directories used by the Wiki."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class MemberInfo:
    id: str
    name_ja: str
    name_zh: str
    generation: int
    status: str
    aliases: tuple[str, ...] = ()
    # Hiragana spellings of the given name (or a surname used alone) and their Chinese form.
    kana: tuple[tuple[str, str], ...] = ()


MEMBERS = (
    MemberInfo("aina", "武田愛奈", "武田爱奈", 1, "graduated", kana=(("あいな", "爱奈"),)),
    MemberInfo("chiharu", "帆風千春", "帆风千春", 1, "graduated", kana=(("ちはる", "千春"),)),
    MemberInfo("kanae", "白沢かなえ", "白泽加奈惠", 1, "graduated", ("白澤加奈惠",), kana=(("かなえ", "加奈惠"),)),
    MemberInfo("mei", "花川芽衣", "花川芽衣", 1, "graduated", kana=(("めい", "芽衣"),)),
    MemberInfo("mizuha", "倉岡水巴", "仓冈水巴", 1, "graduated", kana=(("みずは", "水巴"),)),
    MemberInfo("moe", "涼花萌", "凉花萌", 1, "graduated", kana=(("もえ", "萌"),)),
    MemberInfo("nagomi", "西條和", "西条和", 1, "graduated", kana=(("なごみ", "和"),)),
    MemberInfo("reina", "宮瀬玲奈", "宫濑玲奈", 1, "graduated", ("宮瀨玲奈",), kana=(("れいな", "玲奈"),)),
    MemberInfo("ruri", "海乃るり", "海乃琉璃", 1, "graduated", kana=(("るり", "琉璃"),)),
    MemberInfo("sally", "天城サリー", "天城莎莉", 1, "active"),
    MemberInfo("urara", "高辻麗", "高辻丽", 1, "graduated", kana=(("うらら", "丽"),)),
    # Uta joined in 2019, after the original first-generation members.
    MemberInfo("uta", "河瀬詩", "河濑诗", 1, "active", kana=(("うた", "诗"),)),
    MemberInfo("emma", "月城咲舞", "月城咲舞", 2, "active", kana=(("えま", "咲舞"),)),
    MemberInfo("luna", "四条月", "四条月", 2, "graduated", kana=(("るな", "月"),)),
    MemberInfo("mao", "麻丘真央", "麻丘真央", 2, "active", kana=(("まお", "真央"),)),
    MemberInfo("mina", "清井美那", "清井美那", 2, "graduated", kana=(("みな", "美那"),)),
    MemberInfo("nao", "相川奈央", "相川奈央", 2, "active", kana=(("なお", "奈央"),)),
    MemberInfo("oto", "雨夜音", "雨夜音", 2, "graduated", kana=(("おと", "音"),)),
    MemberInfo("rino", "望月りの", "望月莉乃", 2, "active"),
    MemberInfo("satsuki", "椎名桜月", "椎名樱月", 2, "active", ("椎名櫻月",), kana=(("さつき", "樱月"),)),
    MemberInfo("alice", "黒崎ありす", "黑崎爱丽丝", 3, "active", kana=(("ありす", "爱丽丝"),)),
    MemberInfo("haruka", "三雲遥加", "三云遥加", 3, "active", kana=(("はるか", "遥加"), ("みくも", "三云"))),
    MemberInfo("iko", "桧山依子", "桧山依子", 3, "active"),
    MemberInfo("julie", "吉沢珠璃", "吉泽珠璃", 3, "active", kana=(("じゅり", "珠璃"),)),
    MemberInfo("mana", "橘茉奈", "橘茉奈", 3, "active", kana=(("まな", "茉奈"),)),
    MemberInfo("minami", "南伊織", "南伊织", 3, "active", kana=(("いおり", "伊织"), ("みなみ", "南"))),
    MemberInfo("mirei", "折本美玲", "折本美玲", 3, "active", kana=(("みれい", "美玲"),)),
    MemberInfo("misaki", "北原実咲", "北原实咲", 3, "active", kana=(("みさき", "实咲"),)),
)
MEMBER_BY_ID = {member.id: member for member in MEMBERS}
NAME_MAP = {member.name_ja: member.id for member in MEMBERS}
CANONICAL_JA_NAMES = frozenset(NAME_MAP)
_BY_NAME = {
    name: member
    for member in MEMBERS
    for name in (member.id, member.name_ja, member.name_zh, *member.aliases)
}


MEMBER_NAMES_MARKER = "{{MEMBER_NAMES}}"
GENERATION_LABELS = {1: "一期及补入成员", 2: "二期", 3: "三期"}


def member_name_lines() -> str:
    """Member name list for the translation prompt, one line per generation."""
    lines = []
    for generation, label in GENERATION_LABELS.items():
        members = [member for member in MEMBERS if member.generation == generation]
        mapped = [f"{member.name_ja} → {member.name_zh}" for member in members if member.name_ja != member.name_zh]
        same = [member.name_ja for member in members if member.name_ja == member.name_zh]
        parts = ["、".join(mapped)] if mapped else []
        if same:
            parts.append("中日同形照写：" + "、".join(same))
        kana = [f"{ja} → {zh}" for member in members for ja, zh in member.kana]
        if kana:
            parts.append("平假名称呼：" + "、".join(kana))
        lines.append(f"- {label}：" + "；".join(parts) + "。")
    return "\n".join(lines)


def resolve_member(raw_name: str) -> Optional[MemberInfo]:
    return _BY_NAME.get(raw_name.strip())


def canonical_author_name(raw_name: str) -> Optional[str]:
    member = resolve_member(raw_name)
    return member.name_ja if member else None


def author_id_from_name(raw_name: str) -> Optional[str]:
    member = resolve_member(raw_name)
    return member.id if member else None
