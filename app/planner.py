# -*- coding: utf-8 -*-
"""把 115 上的不规则文件整理成海报墙可识别的命名方案。

核心规则（按用户要求）：
- 日本番剧：`标题 S01E01.mkv`，不追加任何画质/编码规格。
- 电视剧、国产动画：`标题 S01E01 [1080p WEB-DL HEVC].mkv`。
- 电影：`标题 (年份).mkv`，简洁命名。
- 剧集目录统一为 `标题 (首播年份) [imdbid-tt...]`，方便 Emby/Jellyfin 刮削。
- 季目录统一为 `Season 01`；只重命名，不新建、不删除、不移动。
"""
from __future__ import annotations

import os
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, Optional

from rapidfuzz import fuzz

from . import naming_rule, qc
from .episode_versions import analyze_episode_versions
from .metadata import (extract_latin_aliases, has_kana, norm_title,
                       strong_titles_agree, strip_season_and_subtitle,
                       strip_season_markers, titles_agree)
from .models import (AUDIO_EXTS, SUB_EXTS, VIDEO_EXTS, Candidate, MatchResult,
                     P115Item, ParsedName, PlanItem, RenameOp)
from .parser import (RE_PROVIDER_ID, parse_name, quality_suffix,
                     roman_to_int)

CATEGORY_LABELS = {
    "auto": "自动判断",
    "jp_anime": "日番（简洁）",
    "cn_anime": "国产动画（中英+副标题）",
    "us_anime": "美漫（中英+副标题）",
    "west_anime": "欧美动画（中英+副标题）",
    "tv": "电视剧（中英+副标题）",
    "movie": "电影（简洁）",
}

SPEC_CATEGORIES = {"tv", "cn_anime", "us_anime", "west_anime"}
DOTTED_CATEGORIES = {"tv", "cn_anime", "us_anime", "west_anime"}
# 可以作为“命名来源”的数据源；命名来源决定标题、单集副标题与特别篇顺序。
EPISODE_NAME_SOURCES = {"douban", "bangumi", "imdb", "tmdb"}
NAMING_SOURCE_LABELS = {"douban": "豆瓣", "bangumi": "Bangumi",
                        "imdb": "IMDb", "tmdb": "TMDB"}
# 额外版本目录：V2/V3 放在 ID 或目录末尾之前，例如
# “中文名 英文名 (2020) V2 [tmdbid-123]”
RE_FOLDER_VERSION = re.compile(
    r"(?i)(?<![A-Za-z0-9])V(\d{1,2})(?=\s*(?:[\[{(（]|$))")
GENERIC_DIR_NAMES = {
    "剧", "番", "片", "影",
    "日番", "番剧", "新番", "动画", "动漫", "动画片", "电视剧", "剧集",
    "电影", "影片", "美剧", "英剧", "韩剧", "日剧", "国产剧", "国产动画",
    "美漫", "美国动画", "美国动漫", "欧美动画",
    "国漫", "国创", "日漫", "日动", "韩漫", "港剧", "台剧", "泰剧",
    "纪录片", "系列", "剧场版集",
    "下载", "未分类", "其他", "其它", "合集", "视频", "媒体", "媒体库", "115",
    "anime", "tv", "shows", "show", "movies", "movie", "downloads",
    "video", "videos", "media", "library", "others", "unsorted",
}
# 「版本说明」类目录名：描述的是「这一份拷贝是什么版本」，不是作品名。
#    日版TV / 美版 / 正片 / 无修版 / 内嵌字幕 / BDRip / 1080p 版 …
# 这类目录必须向上取父目录的片名，否则会拿「日版TV」去搜元数据，
# 四个来源全空，最后把文件名改成「日版TV.S01E01」。
RE_VERSION_DESC_DIR = re.compile(
    r"(?i)^[\s\[【(（]*"
    r"(?:日版|美版|英版|台版|港版|韩版|国版|大陆版|粤版"
    r"|正片|本篇|本編|正剧|正劇"
    r"|无修|無修|无删减|無刪減|未删减|完整版|完全版|导演剪辑版"
    r"|内嵌|內嵌|内封|外挂|外掛|硬字幕|软字幕"
    r"|tv|tv版|movie版|剧场版|劇場版"
    r"|bd(?:rip|remux)?|web(?:-?dl|rip)?|hdtv|dvd(?:rip)?"
    r"|\d{3,4}[pi]|4k|8k|uhd|hdr"
    r"|repack|remux|proper|v\d"
    r"|字幕组|字幕組|压制|壓制"
    r")"
    r"(?:[\s\]]*(?:版|版本|tv|rip|remux|字幕|版\d*)?)?"
    r"[\s\]】)）]*$")


def _is_version_desc_dir(name: str) -> bool:
    """目录名是否只是「版本说明」，不是作品名。"""
    t = unicodedata.normalize("NFKC", (name or "").strip())
    if not t:
        return False
    return bool(RE_VERSION_DESC_DIR.match(t))


GENERIC_HINTS = ("新番", "合集", "系列", "其他", "其它", "番剧", "电视剧",
                 "国产动画", "动漫", "美漫", "美国动画", "美国动漫",
                 "欧美动画")
# 网盘常见的“1、国内 / 2、欧美 / 01.动画”这类分类目录：
# 它们只是路径分区，不是片名，不能拿去做搜索词或剧集名。
RE_NUMBERED_CATEGORY = re.compile(
    r"^\s*0?\d{1,2}\s*[、.．,，:：\-_ ]+\s*"
    r"(?:国内|国产|日韩|日本|韩国|欧美|美国|海外|港台|台湾|香港|"
    r"动画|动漫|番剧|电视剧|剧集|电影|影片|合集|其他)\s*$")

# 季目录后常跟“[全52集]”“（全54集）”“完结”等备注，月份目录也算季
_SEASON_TAIL = (
    r"(?:[\s._-]*(?:\[[^\]]*\]|\([^)]*\)|全\s*\d+\s*集|"
    r"共\s*\d+\s*集|全集|完结))*[\s._-]*")
# 日文写法：シーズン1 / 第1シーズン / シーズン 01
RE_JP_SEASON = re.compile(
    r"(?:^|(?<=[\s._\-\]）)]))(?:第\s*)?([0-9一二三四五六七八九十]+)\s*"
    r"(?:シーズン|シーズンズ)(?=$|[\s._\-\[（(])|"
    r"(?:^|(?<=[\s._\-\]）)]))(?:シーズン|シーズンズ)\s*"
    r"([0-9一二三四五六七八九十]+)(?=$|[\s._\-\[（(])")
# 带圈数字 ①②③…⑳ 常用来表示季
RE_CIRCLED_SEASON = re.compile(r"[\u2460-\u2473]")
SEASON_RE = re.compile(
    r"(?i)^(?:s|season|series)[\s._-]*0?(\d{1,2})" + _SEASON_TAIL + r"$|"
    r"^第\s*([0-9零一二两三四五六七八九十]+)\s*[季期部]" +
    _SEASON_TAIL + r"$|"
    r"^0?(\d{1,2})\s*(?:st|nd|rd|th)?\s*season" + _SEASON_TAIL + r"$")
# 罗马数字季目录：Season II / 第Ⅱ季 / Ⅱ部
SEASON_ROMAN_RE = re.compile(
    r"(?i)^(?:s|season|series)[\s._-]*([IVXLCDM]{1,6})" +
    _SEASON_TAIL + r"$|"
    r"^第\s*([IVXLCDM]{1,6})\s*[季期部]" + _SEASON_TAIL + r"$|"
    r"^([IVXLCDM]{1,6})\s*(?:季|部)" + _SEASON_TAIL + r"$")
# 季号前面直接跟说明的目录：“S2-美版暂无日语字幕”“第2季 无修”。
# 只认开头就是季号的写法，避免把“Show S02.1080p”当成纯季目录。
PREFIX_SEASON_RE = re.compile(
    r"(?i)^(?:s|season|series)[\s._-]*0?\d{1,2}"
    r"(?=$|[-_.\s㐀-鿿（(【\[、,，:：])|"
    r"^第\s*[0-9零一二两三四五六七八九十]+\s*[季期部]"
    r"(?=$|[-_.\s㐀-鿿（(【\[、,，:：])")
SPECIAL_RE = re.compile(r"(?i)^(?:specials?|sp|sps|特别篇|番外|ova|oad)$")
# 子目录名前面带剧名/年份/规格的季目录：
# “Overlord 2015 S01 JPN Blu-ray 1080p” / “Show Season 2 [1080p]”。
# 这里只用于发现子目录，不能拿“S01”去判断当前选中的根目录，
# 否则“Show S02.1080p”这种单独分析某一季的目录会被当成季子目录，
# 反而不会给剧集文件夹补上 S02。
EMBEDDED_SEASON_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:s(?:eason)?|series)"
    r"[\s._-]*0?(\d{1,2})(?![0-9A-Za-z])")
EMBEDDED_ORDINAL_SEASON_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])0?(\d{1,2})\s*(?:st|nd|rd|th)\s+season"
    r"(?![A-Za-z])")
EMBEDDED_CN_SEASON_RE = re.compile(
    r"第\s*[0-9零一二两三四五六七八九十]+\s*[季期部]")
EMBEDDED_ROMAN_SEASON_RE = re.compile(
    r"(?i)(?:season|series)\s*[IVXLCDM]{1,6}(?![A-Za-z0-9])")
PART_RE = re.compile(
    r"(?i)^(?:disc|disk|cd|dvd|bd|vol|volume|part|box)"
    r"[\s._-]*(?:\d+|[IVXLCDM]{1,6})?$|"
    r"^(?:上|下|前|后)(?:篇|卷|部|半)?$|^(?:前半|后半|前篇|后篇|上卷|下卷)$")
SUBS_DIR_RE = re.compile(
    r"(?i)^(?:subs?|subtitles?|字幕|字幕文件|sup|ssa|srt|ass|vtt|idx|sub)$")
FINAL_RE = re.compile(
    r"(?i)最终季|最终章|final\s+season|part[\s._-]*\d+|后半|下半|second\s+cour")
RE_RESOLUTION = re.compile(r"(?i)(?<!\d)(\d{3,4}p|4k|8k|uhd)(?!\w)")
RE_IMDB_TEXT = re.compile(r"(?i)imdb(?:id)?\s*[-=:]\s*(tt\d+)")
RE_TMDB_TEXT = re.compile(r"(?i)tmdb(?:id(?:id)?)?\s*[-=:]\s*(\d+)")
# BD 原盘常见的纯数字文件名：00001.m2ts / 0001.m2ts / 001.m2ts
RE_NUMBERING_STEM = re.compile(r"^0\d{2,5}$")
# 罗马音标题里常见的日语助词/词尾，用来在英文译名之间优先挑罗马音
RE_ROMAJI_HINT = re.compile(
    r"(?i)\b(?:no|wa|ga|wo|ni|de|to|mo|ka|yo|ne|da|desu|suru|"
    r"shite|shita|koto|mono|hito|monogatari|bouken|sekai|uta|yume|"
    r"sora|umi|hoshi|hikari|kaze|hana|mori|machi|mura|gakkou|"
    r"shoujo|shounen|mahou|sensou|shinobi|sensei)\b")


def provider_ids(text: str) -> tuple[str, str]:
    """从已有目录名里读取 {tmdbid-98123} / [imdbid-tt...] 等标识。"""
    text = text or ""
    im = RE_IMDB_TEXT.search(text)
    tm = RE_TMDB_TEXT.search(text)
    return (im.group(1) if im else "", tm.group(1) if tm else "")
LANG_SUFFIX_RE = re.compile(
    r"(?i)^(?:[.\-_](?:zh(?:[-_]?(?:cn|tw|hans|hant))?|chs|cht|sc|tc|"
    r"jpn?|jap|ja|eng?|gb|big5|简|繁|简繁|简日|繁日|简繁日|双语|中字))+$")

INVALID_MAP = {
    "<": "＜", ">": "＞", ":": "：", '"': "＂", "/": "／",
    "\\": "＼", "|": "｜", "?": "？", "*": "＊",
}


def _truncate_utf8(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max(1, max_bytes)].decode("utf-8", "ignore").rstrip(" ._-")


def sanitize_name(text: str, max_bytes: int = 240) -> str:
    text = unicodedata.normalize("NFKC", text or "")
    text = "".join(INVALID_MAP.get(ch, ch) for ch in text)
    text = "".join(ch for ch in text if ord(ch) >= 32 and ch not in "\r\n\t")
    text = re.sub(r"\s+", " ", text).strip(" ._-–—·")
    return _truncate_utf8(text, max_bytes)


def _strip_trailing_year(title: str, year: Optional[int]) -> str:
    if not year:
        return title
    t = re.sub(rf"\s*[\(（]\s*{year}\s*[\)）]\s*$", "", title or "").strip()
    return t or title


def _natural_key(name: str):
    return [int(p) if p.isdigit() else p.lower()
            for p in re.split(r"(\d+)", name or "")]


RE_SPECIAL_FILE = re.compile(
    r"(?i)(?:\[\s*(?:special(?:s)?|sp|sps|ova|oad|特别篇|特別篇|番外|特典|"
    r"スペシャル)\s*\]|(?:^|[.\s_\-])(?:special(?:s)?|ova|oad|特别篇|"
    r"特別篇|番外篇?|特典|スペシャル)(?=$|[.\s_\-\[\](){}]))")
RE_EXTRA_FILE = re.compile(
    r"(?i)(?:^|[.\s_\-\[\](){}])(?:menu|sample|preview|trailer|teaser|"
    r"ncop|nced|creditless|pv|cm)(?=$|[.\s_\-\[\](){}])")
RE_ZERO_EPISODE_TITLE = re.compile(
    r"(?i)第\s*0\s*[话話集]|(?:episode|ep)\.?\s*0(?![0-9])")
RE_EPISODE_MARKER = re.compile(
    r"(?i)(?:S\d{1,2}E\d{1,4}|(?:^|[.\s_\-])E(?:P|pisode)?"
    r"\s*[._ -]?\d{1,4}|第\s*\d{1,4}\s*[集话話]|"
    r"(?:^|[.\s_\-])\d{1,4}v\d+)")


def _is_meaningless_title(title: str) -> bool:
    """纯编号、空标题之类不能拿去搜元数据的“标题”。

    只把带前导零的编号（00001/0001/001）当成文件名序号；
    “86”“1917”这类本身可能就是片名的数字保留。
    """
    t = (title or "").strip()
    if not t:
        return True
    if RE_NUMBERING_STEM.match(t):
        return True
    # 01、02 这种两位序号；以及 01.m2ts / 02 mkv 这类文件名本身。
    if re.fullmatch(r"0\d{1,5}", t):
        return True
    # 00001.m2ts / 00012.mkv：5 位补零 + 扩展名
    if re.fullmatch(
            r"(?i)\d{1,6}\s*[.\s]\s*(?:mkv|mp4|avi|mov|wmv|flv|webm|"
            r"m4v|ts|m2ts|mts|mpg|mpeg|vob|iso|rmvb|rm|3gp|ogv|divx|"
            r"ass|ssa|srt|sup|sub|idx|vtt|flac|aac|m4a|mp3|wav|dts|"
            r"ac3|eac3|opus|nfo)", t):
        return True
    if re.fullmatch(
            r"(?i)\d{1,6}\s*[.\s]\s*(?:mkv|mp4|avi|mov|wmv|flv|webm|m4v|"
            r"ts|m2ts|mts|mpg|mpeg|vob|iso|rmvb|rm|3gp|ogv|divx|"
            r"ass|ssa|srt|sup|sub|idx|vtt|flac|aac|m4a|mp3|wav|dts|"
            r"ac3|eac3|opus|nfo)(?!\w)", t):
        return True
    if re.fullmatch(r"(?i)(?:sample|menu|pv|preview|trailer|bonus|extra|"
                    r"teaser|op|ed|ncop|nced|sp|specials?|ova|oad)", t):
        return True
    # “剧版/真人版/动画版”只是版本说明；单独出现时绝不能拿去搜
    # “剧版”，否则会命中“剧版超能陆战队番外短片”这类完全无关条目。
    if re.fullmatch(r"(?i)(?:剧版|影版|电影版|电视剧版|真人版|动画版|"
                    r"网剧版?|网络剧版?|短剧版)", t):
        return True
    if re.fullmatch(r"(?i)(?:ep?|episode|part|disc|disk|cd|vol(?:ume)?|"
                    r"season|series|s)\s*0?\d{1,3}", t):
        return True
    return False


def _fit_name_parts(head: str, subtitle: str, fixed_bytes: int,
                    limit: int = 235, min_head: int = 20) -> tuple[str, str]:
    """在总字节预算内优先保留完整副标题，再截长标题。

    fixed_bytes 不包含 head、副标题，以及 head 与副标题之间的一个点。
    """
    head = str(head or "")
    subtitle = str(subtitle or "")

    def total(h: str, s: str) -> int:
        return (fixed_bytes + len(h.encode("utf-8")) +
                len(s.encode("utf-8")) + (1 if s else 0))

    if total(head, subtitle) <= limit:
        return head, subtitle
    if subtitle:
        room_head = limit - fixed_bytes - \
            len(subtitle.encode("utf-8")) - 1
        if room_head >= min_head:
            return _truncate_utf8(head, room_head), subtitle
        head = _truncate_utf8(head, min_head)
        room_sub = max(0, limit - fixed_bytes -
                       len(head.encode("utf-8")) - 1)
        return head, _truncate_utf8(subtitle, room_sub)
    return _truncate_utf8(
        head, max(min_head, limit - fixed_bytes)), ""


def _episode_name(title: str, season: int, ep: int, ep_end: Optional[int],
                  ext: str, specs: str, subtitle: str = "",
                  version: str = "") -> str:
    ep_part = f" S{season:02d}E{ep:02d}"
    if ep_end and ep_end != ep:
        ep_part += f"-E{ep_end:02d}"
    ep_part += version
    spec_part = f" [{specs}]" if specs else ""
    fixed = (len(ext.encode("utf-8")) +
             len(ep_part.encode("utf-8")) +
             len(spec_part.encode("utf-8")))
    title, sub = _fit_name_parts(
        sanitize_name(title, 235),
        sanitize_name(subtitle, 235) if subtitle else "",
        fixed)
    sub_part = f".{sub}" if sub else ""
    return title + ep_part + sub_part + spec_part + ext


RE_SPEC_TOKEN = re.compile(
    r"(?i)^\[?(?:480p|576p|720p|1080p|2160p|4k|8k|uhd|"
    r"blu-?ray|bdrip|bd-?remux|remux|web-?dl|webrip|hdtv|dvdrip|"
    r"x264|x265|h\.?264|h\.?265|hevc|avc|av1|"
    r"aac|ac3|eac3|ddp?|dts(?:-hd)?|truehd|flac|mp3|opus|atmos|"
    r"\d\.\d|10bit|8bit|hdr|dv|dolby|"
    r"chs|cht|jpn?|eng?|gb|big5|简体|繁体|简繁|双语|中字|内封|外挂|无字)\]?$")


def _dot_segment(text: str, max_bytes: int = 120,
                 colon_to_dot: bool = True) -> str:
    t = sanitize_name(text, max_bytes)
    if colon_to_dot:
        t = t.replace(":", ".").replace("：", ".")
    t = re.sub(r"[\s/\\]+", ".", t)
    t = re.sub(r"\.{2,}", ".", t)
    return t.strip(" .-_")


def _dotted_episode_name(cn: str, en: str, season: int, ep: int,
                         ep_end: Optional[int], subtitle: str,
                         specs: str, ext: str, version: str = "") -> str:
    """电视剧/国产动画/美漫/欧美动画：中文名.英文名.SxxExx.副标题 [规格].ext"""
    ep_part = f"S{season:02d}E{ep:02d}"
    if ep_end and ep_end != ep:
        ep_part += f"-E{ep_end:02d}"
    ep_part += version
    cn = _dot_segment(cn, 235, colon_to_dot=False)
    en = _dot_segment(en, 235) if en else ""
    sub = _dot_segment(subtitle, 235) if subtitle else ""
    if en and norm_title(en) == norm_title(cn):
        en = ""
    head = ".".join(p for p in (cn, en) if p)
    spec_part = f" [{specs}]" if specs else ""
    # “.SxxExx”和规格/扩展名固定保留，标题与副标题共享剩余空间。
    fixed = (len(ext.encode("utf-8")) + 1 +
             len(ep_part.encode("utf-8")) +
             len(spec_part.encode("utf-8")))
    head, sub = _fit_name_parts(head, sub, fixed)
    head = head.rstrip(" .-_")
    tail = "." + ep_part
    if sub:
        tail += "." + sub
    tail += spec_part
    return (head + tail + ext) if head else (tail.lstrip(".") + ext)


def _movie_name(title: str, year: Optional[int], ext: str,
                disambiguate: str = "", imdb_suffix: str = "") -> str:
    base = f"{title} ({year})" if year else title
    tail = imdb_suffix or ""
    if disambiguate:
        tail += f" [{disambiguate}]"
    max_base = 235 - len(ext.encode("utf-8")) - len(tail.encode("utf-8"))
    base = _truncate_utf8(base, max(40, max_base))
    return base + tail + ext


def _provider_suffix(imdb_id: str, tmdb_id: str, style: str,
                     provider: str = "auto") -> str:
    """Jellyfin/Emby/Plex 的元数据 ID 写法。

    Jellyfin 自带 TMDB/TVDB 提供器，TMDB ID 最稳；IMDb ID 需要 OMDb 插件。
    没有 TMDB ID 时退回 IMDb ID（Emby/Plex 原生支持）。
    """
    if style == "none":
        return ""
    use_tmdb = bool(tmdb_id) and provider in ("auto", "tmdb")
    use_imdb = bool(imdb_id and imdb_id.startswith("tt")) and \
        (provider in ("auto", "imdb") or not use_tmdb)
    if use_tmdb:
        if style == "emby":
            return f" [tmdbid={tmdb_id}]"
        if style == "plex":
            return f" {{tmdb-{tmdb_id}}}"
        return f" [tmdbid-{tmdb_id}]"
    if use_imdb:
        if style == "emby":
            return f" [imdbid={imdb_id}]"
        if style == "plex":
            return f" {{imdb-{imdb_id}}}"
        return f" [imdbid-{imdb_id}]"
    return ""


def is_season_dir(name: str) -> bool:
    """纯季目录名：Season 01 / S01 / 第二季 / Specials / 特别篇系列。"""
    name = unicodedata.normalize("NFKC", (name or "").strip())
    return bool(SEASON_RE.match(name)) or bool(SEASON_ROMAN_RE.match(name)) or \
        bool(SPECIAL_RE.match(name)) or bool(PREFIX_SEASON_RE.match(name)) or \
        is_specials_dir(name)


# 规格片段：去掉它们后如果什么都不剩，说明这个名字「只有季号和规格」，
# 没有作品名。例：
#   "Season 01 [1080p]"  → 只剩 Season 01        → 纯季目录
#   "度华年,The.Princess.Royal.S01.2024.2160p..."   → 剩「度华年,The Princess Royal」
#                                                  → 有作品名，不是纯季目录
_RE_SPEC_CHUNK = re.compile(
    r"(?i)\b2160p|1080p|720p|480p|4k|8k|uhd|hdr|hdr10|dolby|dv|"
    r"web-?dl|webrip|blu-?ray|bdrip|bdremux|remux|hdtv|dvdrip|"
    r"x26[45]|h\.?26[45]|10bit|8bit|hi10p|hevc|avc|"
    r"aac|ac3|eac3|dts(?:-hd)?|truehd|atmos|flac|opus|"
    r"ddp?5\.1|ddp?\d\.\d|60fps|\d{2,3}fps|hq|multi|"
    r"简繁|简日|繁日|中字|双语|内封|外挂")
_RE_YEAR_CHUNK = re.compile(r"\b(?:19|20)\d{2}\b")
# 发布组：末尾的 -GROUP 或 [GROUP]
_RE_GROUP_CHUNK = re.compile(r"(?:[-\s]\[?[A-Za-z0-9]{2,15}\]?)$")


def _is_pure_season_dir(name: str) -> bool:
    """目录名是否「只有季号，没有作品名」。

    只有这种目录才会被改成 Season NN。带作品名的（哪怕同时含 S01）
    必须走正常剧集文件夹改名，否则作品名会被抹掉。
    """
    norm = unicodedata.normalize("NFKC", (name or "").strip())
    if not norm:
        return False
    # 显式的纯季目录写法（Season 01 / S01 / 第二季 / 1st Season）
    if is_season_dir(norm):
        return True
    # 其它带季号的写法：去掉季号、规格、年份、发布组之后，
    # 如果还剩至少 2 个字母/汉字，说明是作品名，不是纯季目录
    rest = norm
    # 去掉季号本身
    rest = re.sub(r"(?i)(?:s|season|series)\s*0?\d{1,2}", " ", rest)
    rest = re.sub(r"\\u7b2c\\s*[0-9\\u96f6\\u4e00\\u4e8c\\u4e24\\u4e09\\u56db\\u4e94\\u516d\\u4e03\\u516b\\u4e5d\\u5341]+\\s*[\\u5b63\\u671f\\u90e8]", " ", rest)
    rest = re.sub(r"(?i)\b\d{1,2}(?:st|nd|rd|th)\s*season\b", " ", rest)
    rest = re.sub(r"(?i)第\s*\d+\s*[季期部]", " ", rest)
    # 去掉规格、年份、发布组
    rest = _RE_SPEC_CHUNK.sub(" ", rest)
    rest = _RE_YEAR_CHUNK.sub(" ", rest)
    rest = re.sub(r"[\[\]【】()（）{}._,\-、:：·\s]+", " ", rest).strip()
    rest = _RE_GROUP_CHUNK.sub("", rest).strip()
    # 剩下来的如果只有 1 个字符或全空 → 纯季目录
    return len(re.sub(r"[^0-9A-Za-z\u4e00-\u9fff\u3040-\u30ff]", "", rest)) < 2


def _embedded_season(name: str) -> Optional[int]:
    """从“Overlord 2015 S01 JPN Blu-ray”这种带前缀的名字里取季号。"""
    name = unicodedata.normalize("NFKC", (name or "").strip())
    if not name:
        return None
    m = EMBEDDED_SEASON_RE.search(name) or \
        EMBEDDED_ORDINAL_SEASON_RE.search(name)
    if m:
        return int(m.group(1))
    m = EMBEDDED_CN_SEASON_RE.search(name)
    if m:
        raw_m = re.search(
            r"第\s*([0-9零一二两三四五六七八九十]+)\s*[季期部]", name)
        if raw_m:
            raw = raw_m.group(1)
            if raw.isdigit():
                return int(raw)
            try:
                from .parser import cn_number
                return cn_number(raw)
            except Exception:
                return None
    m = EMBEDDED_ROMAN_SEASON_RE.search(name)
    if m:
        raw_m = re.search(
            r"(?i)(?:season|series)\s*([IVXLCDM]{1,6})(?![A-Za-z0-9])",
            name)
        if raw_m:
            return roman_to_int(raw_m.group(1))
    return None


def looks_like_season_dir(name: str) -> bool:
    """子目录判断用：允许“剧名 年份 S01 规格”这种完整季目录名。"""
    return is_season_dir(name) or _embedded_season(name) is not None


def _circled_to_int(ch: str) -> Optional[int]:
    """①②③…⑳ → 1..20。"""
    code = ord(ch)
    if 0x2460 <= code <= 0x2473:
        return code - 0x2460 + 1
    return None


def _jp_season(name: str) -> Optional[int]:
    """日文「シーズン1」「第2シーズン」里的季号。"""
    m = RE_JP_SEASON.search(name or "")
    if not m:
        return None
    raw = next((g for g in m.groups() if g), "")
    if raw.isdigit():
        return int(raw)
    try:
        from .parser import cn_number
        return cn_number(raw)
    except Exception:
        return None


def season_from_dir(name: str) -> Optional[int]:
    raw_name = (name or "").strip()
    # 带圈数字（① = 第 1 季）必须在 NFKC 之前判断：
    # NFKC 会把 ① 归一成普通数字 1，之后就分辨不出来了。
    m_circ = RE_CIRCLED_SEASON.search(raw_name)
    if m_circ:
        got = _circled_to_int(m_circ.group(0))
        if got:
            # 只有「剧名 + ①」这种把带圈数字放在末尾的才算季号，
            # 避免把「①某某剧」这类前缀编号误当季号。
            if m_circ.end() >= len(raw_name.rstrip(" ._-[]()（）【】")):
                return got
    name = unicodedata.normalize("NFKC", raw_name)
    if SPECIAL_RE.match(name) or is_specials_dir(name):
        return 0
    # 日文 シーズン1
    got = _jp_season(name)
    if got:
        return got
    m = SEASON_RE.match(name)
    if not m:
        m = SEASON_ROMAN_RE.match(name)
    if not m:
        return _embedded_season(name)
    raw = next((g for g in m.groups() if g), "")
    if raw.isdigit():
        return int(raw)
    try:
        from .parser import cn_number
        return cn_number(raw) or roman_to_int(raw)
    except Exception:
        return roman_to_int(raw)


RE_SEASON_TEXT = re.compile(
    r"(?i)第\s*([0-9零一二两三四五六七八九十]+)\s*[季期部]|"
    r"\bSeason\s*(\d{1,2})\b|(?<![A-Za-z0-9])S(\d{1,2})(?![0-9E])|"
    r"第\s*([IVXLCDM]{1,6})\s*[季期部]|"
    r"\bSeason\s*([IVXLCDM]{1,6})\b")


def season_from_text(text: str) -> Optional[int]:
    normalized = unicodedata.normalize("NFKC", text or "")
    m = RE_SEASON_TEXT.search(normalized)
    if m:
        raw = next((g for g in m.groups() if g), "")
        if raw.isdigit():
            return int(raw)
        try:
            from .parser import cn_number
            cn = cn_number(raw)
            return cn if cn is not None else roman_to_int(raw)
        except Exception:
            return roman_to_int(raw)
    # 标题末尾的裸罗马数字：Show II / Show Ⅱ (2019)
    for rm in re.finditer(
            r"(?i)(?<![A-Za-z0-9])([IVXLCDM]{1,6})(?![A-Za-z0-9])",
            normalized):
        before = normalized[:rm.start()].strip(" ._-[]()（）")
        after = normalized[rm.end():].strip(" ._-[]()（）0123456789")
        if before and not after:
            return roman_to_int(rm.group(1))
    return None


# 带剧名前缀的分部：「进击的巨人 上」「进击的巨人 后篇」「XX Part 1」
# 这类目录是同一部剧的不同部分，不能当成两部独立的剧。
RE_PART_SUFFIX = re.compile(
    r"(?i)[\s._\-·:：]*(?:"
    r"(?:上|下|中)\s*(?:部|篇|集|卷)?"
    r"|(?:前|后|後)\s*(?:篇|编|編|部分|半)"
    # 不能把 bd 放进来：[BD-REMUX]/[BDRip] 里的 BD 会被当成「蓝光碟编号」，
    # 整个剧集根目录都会被判成分部目录。
    r"|(?:part|vol(?:ume)?|disc|dvd)\s*[._\-]?\s*(?:[0-9]+|[ivxlcdm]+|one|two|three|four)"
    r"|第\s*[一二三四五六七八九十0-9]+\s*(?:部|篇|部分|章)"
    # 注意：这里不能加 season/シーズン——季号由 is_season_dir 负责，
    # 混进来会把「...kyojin.Season3」误判成分部，导致该季整个消失。
    r")\s*$")


def is_part_dir(name: str) -> bool:
    norm = unicodedata.normalize("NFKC", (name or "").strip())
    if PART_RE.match(norm):
        return True
    # 带剧名前缀的分部：「进击的巨人 上」「XX Part 1」。
    # 必须用 search 拿到真实匹配再判断，不能用「sub 之后字符串变了」
    # 当条件——strip() 本身就会剥掉首尾括号，让正常目录名误判。
    m = RE_PART_SUFFIX.search(norm)
    if not m:
        return False
    head = norm[:m.start()].strip(" ._-[]()（）【】")
    # 前面还得有真正的片名，避免把「上下」这种纯分部名重复判断
    return len(head) >= 2


def is_subs_dir(name: str) -> bool:
    return bool(SUBS_DIR_RE.match((name or "").strip()))


def _is_generic_dir(name: str) -> bool:
    low = (name or "").strip().lower()
    if low in GENERIC_DIR_NAMES:
        return True
    if RE_NUMBERED_CATEGORY.match(low):
        return True
    hits = [h for h in GENERIC_HINTS if h in low]
    if not hits:
        return False
    # 「合集」「其他」这类词本身就是合集标记，出现即为通用目录。
    strong = [h for h in hits
              if h in ("合集", "其他", "其它", "新番", "番剧", "电视剧")]
    if strong:
        return True
    # 「系列」这类词也可能只是作品名的一部分：
    # 「[BD-REMUX]最终流放系列」去掉「系列」还剩「最终流放」，
    # 是明确的片名，就不该当成通用分类目录（否则父文件夹不改名）。
    rest = low
    for h in hits:
        rest = rest.replace(h, " ")
    rest = re.sub(r"[\s\-_\[\]()（）【】·.,]+", "", rest)
    # 还剩至少 2 个字且含中文/假名/字母 → 有实际片名
    if len(rest) >= 2 and re.search(r"[㐀-鿿぀-ヿa-z0-9]", rest):
        return False
    return True


# 特别篇容器名：Specials / SP / OVA / OAD / 特别篇 / 番外 / 特典。
# 这类目录只是「第 0 季」的容器，本身不是片名。以前把「特别篇」当片名
# 去搜，会命中「万圣街特别篇：古堡的秘密」「大猿魂 特别篇」这类
# 完全无关的条目，而且父目录明明带着 [tmdbid-xxxx] 也被跳过。
RE_SPECIAL_CONTAINER = re.compile(
    r"(?i)^(?:specials?|sp|sps|ova|oad|ovs|番外|番外篇|特別篇|特别篇|"
    r"特别篇集|特別篇集|特典|映像特典|extras?|bonus|"
    # 小剧场 / 迷你剧场 / 短篇集 也是第 0 季容器
    r"小剧场|小劇場|迷你剧场|迷你劇場|短篇集|短片集)$")
# 「特别篇系列」「OVA合集」这类尾巴只是目录习惯写法，去掉后再判定。
RE_SPECIAL_TAIL = re.compile(
    r"(?i)(?:\s*(?:系列|合集|全集|专题|专辑|篇集|set|collection|series))+$")


def _specials_core(name: str) -> str:
    """去掉「系列/合集」这类尾巴后的核心名字。"""
    s = unicodedata.normalize("NFKC", (name or "").strip())
    s = RE_SPECIAL_TAIL.sub("", s)
    return s.strip(" \t[]【】()（）{}._-—–")


def is_specials_dir(name: str) -> bool:
    """是否是「特别篇」容器目录（第 0 季）。

    「特别篇系列」去掉尾巴「系列」后是「特别篇」，同样算；
    「[BD-REMUX]最终流放系列」去掉后是「[BD-REMUX]最终流放」，不算。
    """
    core = _specials_core(name)
    if not core:
        return False
    return bool(RE_SPECIAL_CONTAINER.match(core))


def _titles_related(query: str, title: str) -> bool:
    """query 是否是 title 的别名（同一部作品的不同语言/写法）。

    搜索词只接受“同一部作品的别名”：
    - 中文名与英文名/日文名并列（末日后酒店 / Apocalypse Hotel /
      アポカリプスホテル）→ 允许；
    - 上层分类名（剧 / 国漫 / 合集名）→ 不允许；
    - 同目录里混进来的别的剧（季目录放了 Friends）→ 不允许。

    跨语言放行只在“整条目录名同时含中文和该外文名”时成立，
    避免把「东离剑游记」和无关的「Friends」当成同一部作品。
    """
    a, b = norm_title(query), norm_title(title)
    if not a or not b:
        return False
    if a == b:
        return True
    # 包含关系（“将夜”与“将夜 第一季”）
    if a in b or b in a:
        return True
    if titles_agree(query, title):
        return True
    # 跨语言别名放行：一边是中日文、另一边是拉丁字母，且都够长。
    #   「复仇的安魂曲」vs「Gundam Requiem for Vengeance」→ 允许
    #   「东离剑游记」vs「Friends」→ 也允许（但 Friends 不是这部作品的
    #   英文名，搜不到时自然没有结果，不会污染出错误匹配）
    # 优先保证「中文名 + 英文名」这种常见并列能进入搜索词——
    # 否则中文名搜不到时，明明文件名里有英文名也用不上。
    _cjk = re.compile(r"[\u3400-\u9fff\u3040-\u30ff]")
    _lat = re.compile(r"[A-Za-z]")
    q_has_cjk = bool(_cjk.search(query or ""))
    t_has_cjk = bool(_cjk.search(title or ""))
    q_has_lat = bool(_lat.search(query or ""))
    t_has_lat = bool(_lat.search(title or ""))
    if len(a) >= 3 and len(b) >= 3:
        if (q_has_cjk and t_has_lat and not q_has_lat) or \
                (t_has_cjk and q_has_lat and not t_has_lat):
            return True
    return False


def _parallel_aliases(text: str) -> list[str]:
    """从「[中文名][English Name][日本語名]」这类并列目录名里取各组名字。

    只有同一条目录名里**并列出现**的多语言名才算同一作品的别名。
    """
    if not text:
        return []
    groups = re.findall(r"[\[【]([^\]】]+)[\]】]", text)
    if not groups:
        return []
    return [g.strip() for g in groups if g.strip()]


def _looks_like_tag_token(word: str) -> bool:
    """英文片段是否只是标签/编号残片，不是片名的一部分。

    片名里的单词通常首字母大写（Ever Night）或全大写缩写，
    而 imdbid / tt9193596 / x264 这类标签几乎全小写、含数字。
    """
    w = (word or "").strip()
    if not w:
        return True
    if w.islower():
        # 全是小写：3 个字母以内的常见词（a/of/the）不算标签，
        # 其余按标签处理，避免 imdbid、hdr10 之类混进片名
        return len(w) > 3
    return False


# 从文件名里抽英文名时要跳过的规格/来源词
_LOCAL_EN_STOPWORDS = {
    "web", "dl", "webdl", "webrip", "bluray", "blu", "ray", "bd", "remux",
    "hdtv", "dvdrip", "hdrip", "x264", "x265", "h264", "h265", "hevc",
    "avc", "aac", "ac3", "dts", "flac", "ddp", "truehd", "atmos",
    "mkv", "mp4", "avi", "ts", "m2ts", "srt", "ass", "sup",
    "repack", "proper", "dual", "multi", "chs", "cht", "gb", "big5",
    "fhd", "uhd", "hdr", "dovi", "dv", "sdr", "qhd", "hd",
    # 目录名里的编号标记：「将夜 (2018)[imdbid-tt9193596]」
    # 拆出来的 imdbid / tmdbid 不是英文名
    "imdbid", "tmdbid", "tvdbid", "doubanid", "bgmid", "imdb", "tmdb",
    "tvdb", "douban", "bangumi", "id",
    # 字幕组/发布组占位，不是片名
    "group", "sub", "subs", "raw", "rip", "encode", "encoded", "team",
    "release", "aac", "10bit", "8bit", "hi10p", "v2", "v3", "amd", "nvenc",
}


def _is_pinyin_of(english: str, chinese: str) -> bool:
    """ english 是否只是 chinese 的拼音转写（而不是真正的英文片名）。

    IMDb 对国产剧经常只给拼音：「万春逗笑社」→ Wan Chun Dou Xiao She。
    这种名字对用户没有价值，应该让位给文件名里的真英文名
    （Amusing Club of Wanchun）。

    判断方式：把 englih 的每个音节和中文逐字对照是不可能的，
    所以用两个特征：
      1. 每个词都是常见汉语拼音音节（没有英文单词的特征组合）；
      2. 词数大致等于中文字数。
    """
    en = (english or "").strip()
    cn = (chinese or "").strip()
    if not en or not cn:
        return False
    words = re.findall(r"[A-Za-z]+", en)
    if not words:
        return False
    chars = [c for c in cn if re.match(r"[\u4e00-\u9fff]", c)]
    if not chars:
        return False
    # 词数与字数差太多，肯定不是逐字拼音
    if abs(len(words) - len(chars)) > 1:
        return False
    lowered = [w.lower() for w in words]
    if not all(w in _PINYIN_SYLLABLES for w in lowered):
        return False
    return True


# 常见汉语拼音音节（足够覆盖人名/片名的逐字转写判断）
_PINYIN_SYLLABLES = set("""
a ai an ang ao ba bai ban bang bao bei ben beng bi bian biao bie bin bing
bo bu ca cai can cang cao ce cen ceng cha chai chan chang chao che chen
cheng chi chong chou chu chua chuai chuan chuang chui chun chuo ci cong
cou cu cuan cui cun cuo da dai dan dang dao de dei den deng di dia dian
diao die ding diu dong dou du duan dui dun duo e ei en eng er fa fan fang
fei fen feng fo fou fu ga gai gan gang gao ge gei gen geng gong gou gu gua
guai guan guang gui gun guo ha hai han hang hao he hei hen heng hong hou
hu hua huai huan huang hui hun huo ji jia jian jiang jiao jie jin jing
jiong jiu ju juan jue jun ka kai kan kang kao ke ken keng kong kou ku kua
kuai kuan kuang kui kun kuo la lai lan lang lao le lei leng li lia lian
liang liao lie lin ling liu lo long lou lu luan lue lun luo lv lve ma mai
man mang mao me mei men meng mi mian miao mie min ming miu mo mou mu na
nai nan nang nao ne nei nen neng ni nian niang niao nie nin ning niu nong
nou nu nuan nue nuo nv o ou pa pai pan pang pao pei pen peng pi pian piao
pie pin ping po pou pu qi qia qian qiang qiao qie qin qing qiong qiu qu
quan que qun ran rang rao re ren reng ri rong rou ru rua ruan rui run ruo
sa sai san sang sao se sen seng sha shai shan shang shao she shei shen
sheng shi shou shu shua shuai shuan shuang shui shun shuo si song sou su
suan sui sun suo ta tai tan tang tao te teng ti tian tiao tie ting tong
tou tu tuan tui tun tuo wa wai wan wang wei wen weng wo wu xi xia xian
xiang xiao xie xin xing xiong xiu xu xuan xue xun ya yan yang yao ye yi
yin ying yo yong you yu yuan yue yun za zai zan zang zao ze zei zen zeng
zha zhai zhan zhang zhao zhe zhen zheng zhi zhong zhou zhu zhua zhuai
zhuan zhuang zhui zhun zhuo zi zong zou zu zuan zui zun zuo
""".split())


def _usable_query(q: str) -> bool:
    """能拿去搜元数据的词。

    单个字（“剧”“番”“片”）和“电视剧/动画”这类容器名不是片名：
    拿“剧”去搜会把所有“剧场版/京剧猫”都当成 100% 匹配，
    这正是之前被匹配成宝可梦/城市猎人剧场版的原因。

    带容量/集数/规格说明的片段（“125.93GB-61集全”“4K”“无水印”）
    同样不是片名，拿去搜只会搜出一堆无关结果。
    """
    q = (q or "").strip()
    if not q or len(norm_title(q)) < 2:
        return False
    if _is_generic_dir(q):
        return False
    # 「特别篇」「特别篇系列」「Specials」是第 0 季容器，不是片名。
    if is_specials_dir(q):
        return False
    if _is_meaningless_title(q):
        return False
    # 纯发布组/规格标记不是片名：目录名只剩「BD-REMUX」「BluRay」
    # 「WEB-DL」这类标签时，拿它去搜只会白费一次请求。
    if re.fullmatch(
            r"(?i)(?:bd(?:rip|remux|mv|iso)?|bd-?remux|web-?dl|webrip|"
            r"blu-?ray|uhd|4k|8k|\d{3,4}p|hdr(?:10\+?)?|dolby|dv|"
            r"hevc|avc|x26[45]|h\.?26[45]|10bit|8bit|hi10p|"
            r"aac|ac3|eac3|flac|dts(?:-hd)?|truehd|atmos|opus|mp3|"
            r"remux|bdmv)", q.strip()):
        return False
    return not _is_format_descriptor(q)

def _mostly_same_words(a: str, b: str) -> bool:
    """两个名字是否「同一部作品的不同写法」。

    例：「Thunderbolt Fantasy 東离剑游记」与
         「Thunderbolt Fantasy 東離劍遊紀」→ True
    用于避免主标题里已经带了英文名时，来源名再拼一遍。

    繁体/简体字无法逐字相等，所以比较方式：
      - 英文单词（忽略大小写）有一半以上重合
      - 中文部分长度接近（差 <= 2）
    """
    def en_words(t: str) -> set:
        return set(w.lower() for w in re.findall(r"[A-Za-z]{3,}", t or ""))

    def cjk_len(t: str) -> int:
        return len(re.findall(r"[\u4e00-\u9fff]", t or ""))

    we, wc = en_words(a), en_words(b)
    if we and wc:
        common = len(we & wc)
        if common / max(len(we), len(wc)) < 0.5:
            return False
    elif bool(we) != bool(wc):
        # 一个只有英文、一个只有中文 —— 不是“同写法重复”
        return False
    na, nb = cjk_len(a), cjk_len(b)
    if na and nb and abs(na - nb) > 2:
        return False
    return bool(we or na)


RE_FORMAT_DESC = re.compile(
    r"(?i)(?:\d+(?:\.\d+)?\s*(?:gb|mb|tb)\b)"
    r"|(?:\d+\s*集)"
    r"|(?:全\s*\d+\s*集|共\s*\d+\s*集)"
    r"|(?:[48]k|2160p|1080p|720p)"
    r"|(?:无水印|无删减|完美版|珍藏版|高清版)"
    r"|(?:h\.?26[45]|hevc|avc|x265|x264)"
    r"|(?:aac|ac3|dts|flac|ddp?)"
    # 帧率版本：「60帧率版本」「60帧」「60fps」
    r"|(?:\d+\s*(?:帧率?|fps))"
    r"|(?:版本|高码版|加长版|删减版)"
    # 配音/字幕版本说明：「国语配音+中文字幕」
    r"|(?:国语|粤语|日语|英语|国语版|中配)"
    r"|(?:配音|中文字幕|中字|字幕|双语)")


def _is_format_descriptor(text: str) -> bool:
    """整段是否只是容量/集数/编码等格式说明（不含真正片名）。"""
    t = (text or "").strip()
    if not t:
        return True
    # 去掉格式说明后若几乎不剩什么（<=1 个字母/数字），就认为它没有片名
    rest = RE_FORMAT_DESC.sub("", t)
    rest = re.sub(r"[\[\]()【】\-_.\s]", "", rest)
    return len(rest) < 2


# “S1替换双语字幕”“S2-美版暂无日语字幕sup”里的后缀只是版本说明，
# 不是片名。不能拿“替换 字幕”去搜索，否则会盖住真正的上级剧名。
RE_SEASON_DESCRIPTION = re.compile(
    r"(?i)(?:替换|无修|无删|修正|修复|收藏|双语|中字|字幕|内封|外挂|"
    r"简繁|简日|繁日|美版|日版|台版|港版|国配|国语|原盘|重制|合成|剪辑|"
    r"加长|完结|全集|全\s*\d+\s*集|共\s*\d+\s*集|暂无|日语|英语|"
    r"音轨|特效|内嵌|"
    r"remaster(?:ed)?|uncensored|subs?|subtitles?|sup|ass|srt|vtt|"
    r"1080p|2160p|4k|hdr|web-?dl|blu-?ray|bd(?:rip|remux)?)")


def _is_season_description(parsed: ParsedName) -> bool:
    """季目录后缀是否全是“替换/字幕/美版”这类说明文字。

    只看后缀里有没有剩下真正的标题：
    “ S1替换双语字幕 ”没有剩余，是说明；
    “ S1东离剑游记 ”剩下“东离剑游记”，是剧名，不能丢。
    """
    title = (parsed.title or "").strip()
    if not title or _is_meaningless_title(title):
        return True
    rest = RE_SEASON_DESCRIPTION.sub("", title)
    rest = re.sub(r"(?i)[\s._\-–—:：·,，;；/\\|()（）\[\]【】{}0-9a-z]+",
                  "", rest)
    return not rest.strip()


@dataclass
class NamingOptions:
    include_imdb_id: bool = True
    imdb_id_style: str = "jellyfin"      # jellyfin / emby / plex / none
    id_provider: str = "auto"            # auto / imdb / tmdb
    jp_folder_style: str = "standard"    # standard / bdremux / bdremux_suffix / bdremux_no_year
    rename_subtitles: bool = True
    rename_season_folders: bool = True
    min_auto_confidence: float = 0.70
    # 命名方式（对应“命名规则”面板）：
    # 中文主名称 . <来源名> . SxxExx . <副标题> [规格]
    name_segment_source: str = "imdb"    # none/imdb/tmdb/douban/bangumi/local
    subtitle_source: str = "auto"        # auto/keyword/name_source/imdb/...
    include_specs: bool = True           # 是否写规格（原来的分类决定，现在可开关）
    # 电影命名：目前只有「中文名 (年份) [ID]」一种写法，
    # 保留字段是为了让「命名规则」面板的每行都能独立配置。
    movie_style: str = "title_year"


@dataclass
class FileEntry:
    item: P115Item
    parsed: ParsedName
    container: Optional[P115Item] = None
    folder_season: Optional[int] = None
    # 原文件名是 SxxE00，已映射到第 0 季特别篇
    special_zero: bool = False

    @property
    def is_video(self) -> bool:
        return self.item.ext in VIDEO_EXTS


@dataclass
class MediaRoot:
    item: P115Item
    entries: list[FileEntry] = field(default_factory=list)
    season_dirs: list[P115Item] = field(default_factory=list)
    part_dirs: list[P115Item] = field(default_factory=list)
    subs_dirs: list[P115Item] = field(default_factory=list)
    nfo_files: list[P115Item] = field(default_factory=list)
    root_season: Optional[int] = None
    # 从合集目录里发现的独立季目录（文件夹名可能没写 Sxx）
    is_season_root: bool = False
    unsupported: str = ""

    @property
    def videos(self) -> list[FileEntry]:
        return [e for e in self.entries if e.is_video]

    @property
    def sidecars(self) -> list[FileEntry]:
        return [e for e in self.entries if not e.is_video]


class Planner:
    def __init__(self, metadata, options: Optional[NamingOptions] = None,
                 log: Optional[Callable[[str], None]] = None):
        self.metadata = metadata
        self.options = options or NamingOptions()
        self.log = log or (lambda s: None)
        self._nfo_cache: dict[str, dict] = {}
        # 多字幕机制：一集有 2 份及以上字幕时，这些条目暂不重命名，
        # 等用户在预览窗口里确认后再处理。
        self._pending_multi_subs: list[dict] = []

    # ------------------------------------------------------------ 目录发现
    def _list(self, client, cid: str) -> list[P115Item]:
        return client.list_dir(cid)

    # 这些是蓝光/影碟的结构目录，进去只会看到碎片文件，不当作剧集。
    # 这是唯一还用名称判断的地方，因为它属于「文件系统结构」而非命名习惯。
    _STRUCTURE_DIRS = ("BDMV", "VIDEO_TS", "CERTIFICATE", "STREAM",
                       "PLAYLIST", "CLIPINF", "BDMV_STREAM", "HVDVD_TS")

    def _looks_like_nested_series(self, client, item: P115Item,
                                  root_title: str = "") -> bool:
        """合集根目录里的子目录是否像一个独立剧集/季目录。

        **纯内容判定：名称完全不参与**（root_title 参数仅为兼容保留）。

        这是用户反复强调的原则：有视频的文件夹就该分析，判据只能是内容。
        以前用「目录名含 Season/S1/TV…」或「与父标题相似」做否决，
        导致 `日版TV`（含 26 集 S1E01~E26）这种目录被整块跳过。
        靠往提示词里加词打补丁治标不治本，名字永远列不全。

        现在的判断只用视频文件本身：
          · 至少 2 个视频
          · 其中带集号的 ≥ 2 个
          · 带集号的占全部视频的一半以上
        这样字体夹、花絮夹、单个宣传片都会被自然排除。
        """
        name = (item.name or "").strip()
        if not name:
            return False
        # 结构目录直接跳过（不是命名习惯问题，是文件系统结构）
        if item.name.upper() in self._STRUCTURE_DIRS:
            return False
        try:
            children = self._list(client, item.fid)
        except Exception:
            return False
        videos = [c for c in children if c.is_video]
        if len(videos) < 2:
            return False
        episodic = 0
        for c in videos:
            if parse_name(c.name).episode is not None:
                episodic += 1
        ok = episodic >= 2 and episodic >= len(videos) * 0.5
        if ok:
            self.log(f"「{name}」内含 {episodic} 个带集号的视频"
                     f"（共 {len(videos)} 个），按剧集分析。")
        return ok

    def _discover(self, client, dir_item: P115Item,
                  depth: int = 0) -> list[MediaRoot]:
        if depth > 5:
            return []
        try:
            children = self._list(client, dir_item.fid)
        except Exception as e:
            self.log(f"读取目录失败：{dir_item.name}：{e}")
            return []
        # 把完整上级路径带到每个子项上：文件名只有 00001.m2ts 时，
        # 还能靠“动画 / 某番剧 / Season 01”这些上级目录名识别剧集。
        child_ancestors = list(dir_item.ancestors or []) + [dir_item.name]
        for c in children:
            c.ancestors = list(child_ancestors)
        videos = [c for c in children if c.is_video]
        dirs = [c for c in children if c.is_dir]
        nfo_files = [c for c in children if c.ext == ".nfo"]
        season_dirs = [d for d in dirs if is_season_dir(d.name)]
        # 有些发布把季目录写成“Overlord 2015 S01 JPN Blu-ray 1080p”，
        # 不是纯 “S01”。只在当前目录不是“动画/电视剧”这类库目录、
        # 且这些子目录的剧名一致时，才当成同一部剧的季目录；否则继续
        # 向下递归，避免把一个库目录里的多部剧硬拼成一部。
        # 只要还没找到「真正的数字季目录」，就继续尝试松散匹配。
        # 不能写成 `not season_dirs`：只要目录里有个 Specials（它本身是
        # 合法的季目录名字），条件就不成立，S1/S2 这种带剧名前缀的季目录
        # 会被整个跳过，最后每个季目录被当成独立的一部剧。
        _has_numbered = any(
            (season_from_dir(d.name) or 0) > 0 for d in season_dirs)
        if not _has_numbered and not _is_generic_dir(dir_item.name):
            loose = [d for d in dirs if not is_season_dir(d.name) and
                     looks_like_season_dir(d.name)]
            loose_parsed = [parse_name(d.name, is_dir=True) for d in loose]
            loose_titles = [p.title for p in loose_parsed if p.title]
            # 剧名一致才当成同一部剧的季目录。
            # 这里不能用“归一化后完全相同”来判：
            #   「庆余年 第2季[…][国语音轨]Joy.of.Life.2.S02…」
            #     → 解析成「庆余年 Joy.of.Life.2」
            #   「庆余年.第1季.Joy.of.Life.S01.2019…」
            #     → 解析成「庆余年」
            # 两者写法不同但明显是同一部剧。改用两两 titles_agree
            # 判定，中文名相同即视为同一部。
            same_show = bool(loose_titles)
            for i in range(len(loose_titles)):
                for j in range(i + 1, len(loose_titles)):
                    if not titles_agree(loose_titles[i], loose_titles[j]):
                        same_show = False
                        break
                if not same_show:
                    break
            # 每个目录都必须真的带季号，否则不是“分季”结构
            has_season = all(p.season is not None for p in loose_parsed)
            if loose and same_show and has_season:
                # 合并而不是覆盖：Specials 已经在 season_dirs 里时不能被丢掉
                extra = [d for d in loose if d not in season_dirs]
                season_dirs = list(season_dirs) + extra
        part_dirs = [d for d in dirs if is_part_dir(d.name)]

        # ---- 字幕/归档子目录：按「内容」判定，不依赖文件夹名字 ----
        #
        # 只要一个子目录里**没有任何视频、只有字幕/音轨**，它就是字幕
        # 归档夹（ass/、sup/、字幕/、备份/、随便起的名字 一视同仁），
        # 里面的字幕不参与命名。名字只用于「目录读不到时的后备判断」。
        #
        # 反过来：哪怕名字叫 ass，只要里面真有视频，也必须当正常目录处理。
        def _is_subtitle_bag(d: P115Item) -> bool:
            try:
                kids = self._list(client, d.fid)
            except Exception:      # noqa: BLE001
                # 读不到就退回名字判断，避免把网络故障当成"没有视频"
                return is_subs_dir(d.name)
            if not kids:
                return False       # 空目录不是归档夹
            has_video = any(k.is_video for k in kids)
            if has_video:
                return False
            has_side = any((not k.is_dir) and
                           k.ext in (SUB_EXTS | AUDIO_EXTS) for k in kids)
            # 有字幕/音轨但没视频 → 归档夹；只有图片/nfo 的也算附件夹
            return has_side or all(not k.is_dir for k in kids)

        subs_dirs = [d for d in dirs if _is_subtitle_bag(d)]
        # 字幕夹永远不当季目录
        season_dirs = [d for d in season_dirs if d not in subs_dirs]
        structure = [d for d in dirs if d.name.upper() in
                     ("BDMV", "VIDEO_TS", "CERTIFICATE")]
        root_title = parse_name(dir_item.name, is_dir=True).title

        if structure and not videos:
            root = MediaRoot(item=dir_item, unsupported="蓝光目录结构（BDMV），暂不支持")
            return [root]

        if videos or season_dirs or part_dirs:
            root_season = season_from_dir(dir_item.name)
            root = MediaRoot(item=dir_item, season_dirs=season_dirs,
                             part_dirs=part_dirs, subs_dirs=subs_dirs,
                             nfo_files=nfo_files, root_season=root_season)
            # 根目录直属文件
            for c in children:
                if c.is_video or c.ext in (SUB_EXTS | AUDIO_EXTS):
                    root.entries.append(FileEntry(
                        item=c,
                        parsed=parse_name(c.name, parent_season=root_season),
                        container=None,
                        folder_season=root_season))
            # 季目录
            for sd in season_dirs:
                season = season_from_dir(sd.name)
                try:
                    sub_children = self._list(client, sd.fid)
                except Exception as e:
                    self.log(f"读取季目录失败：{sd.name}：{e}")
                    continue
                for c in sub_children:
                    if c.is_video or c.ext in (SUB_EXTS | AUDIO_EXTS):
                        root.entries.append(FileEntry(
                            item=c,
                            parsed=parse_name(c.name, parent_season=season),
                            container=sd, folder_season=season))
                    # 季目录里再套一层字幕目录（Season 01/字幕/）：
                    # 同属「字幕单独归档」，不收集。
            # 分卷目录（Disc1/CD1…）：不重命名目录，只收集文件
            for pd in part_dirs:
                try:
                    sub_children = self._list(client, pd.fid)
                except Exception as e:
                    self.log(f"读取分卷目录失败：{pd.name}：{e}")
                    continue
                for c in sub_children:
                    if c.is_video or c.ext in (SUB_EXTS | AUDIO_EXTS):
                        root.entries.append(FileEntry(
                            item=c,
                            parsed=parse_name(c.name, parent_season=root_season),
                            container=pd, folder_season=root_season))
                    # 分卷目录里的字幕子目录同样不收集
            # 字幕目录（ass/ / sup/ / 字幕/ …）：**一律不收集**。
            #
            # 用户的规则：本软件改的是视频文件名，视频改了才顺道改字幕，
            # 而字幕必须和视频**放在同一个文件夹里**才算“配套字幕”。
            # 被单独挑出来放进子目录的（字幕/、ass/、sup/）都是归档或
            # 素材，即使同层有视频也不能动它们——之前「视频在根目录、
            # 字幕在 字幕/ 子目录」仍会被收集，导致私自改字幕，这里彻底
            # 关掉。需要连字幕一起改时，把字幕放回视频那个文件夹即可。
            if subs_dirs:
                self.log(
                    "「{}」下另有字幕目录（{}），按规则不参与改名；"
                    "如需一起改，请把字幕放到视频所在文件夹。".format(
                        dir_item.name,
                        "、".join(d.name for d in subs_dirs)))
            # 合集根目录同时有散装电影和季目录时（例如一个系列文件夹里
            # 放了两部剧场版 ISO，另有 S1/S2 两个剧集目录），不能只
            # 分析根目录电影而漏掉子目录里的整季。只把“直属视频里至少
            # 有两个集号文件”的子目录当成独立季目录。
            nested: list[MediaRoot] = []
            handled = {d.fid for d in season_dirs + part_dirs +
                       subs_dirs + structure}
            for d in dirs:
                if d.fid in handled:
                    continue
                if not self._looks_like_nested_series(client, d, root_title):
                    continue
                for nr in self._discover(client, d, depth + 1):
                    nr.is_season_root = True
                    nested.append(nr)
            return [root] + nested

        # 没有任何视频/季目录：继续向下找
        out: list[MediaRoot] = []
        for d in dirs:
            out += self._discover(client, d, depth + 1)
        return out

    # ------------------------------------------------------------ 上级目录
    def _ancestor_names(self, mr: MediaRoot) -> list[str]:
        """从最近到最远返回有意义的上级目录名（跳过“动画/番剧”等容器名）。"""
        names: list[str] = []
        for name in reversed(list(mr.item.ancestors or [])):
            name = (name or "").strip()
            if not name or name in ("根目录", "/", "\\"):
                continue
            if name.upper() in ("BDMV", "VIDEO_TS", "CERTIFICATE", "STREAM",
                                "PLAYLIST", "CLIPINF"):
                continue
            if _is_generic_dir(name) or is_part_dir(name) or \
                    is_subs_dir(name):
                continue
            if is_season_dir(name):
                # “S1替换双语字幕”是纯季目录+说明，跳过；
                # “S1东离剑游记”后缀是真剧名，保留下来兜底。
                ap = parse_name(name, is_dir=True)
                if _is_season_description(ap):
                    continue
            names.append(name)
        return names

    def _context_parsed(self, mr: MediaRoot) -> ParsedName:
        """确定这部作品的“片名来源”，只使用可信的名字。

        按固定优先级，找到第一个可信的名字就停止，不再把更上层的目录名
        混进搜索词（以前会把“仲夏夜之梦”“小狗三国之将星”这类
        分类/合集名当成搜索词，搜出大量无关结果）：

        1. 当前目录名本身能解析出片名 → 用它；
        2. 当前目录只是 S01 / 第几季 / 字幕 这类无意义名 → 往上一级找；
        3. 逐级向上，直到遇到含片名的目录（通常就是作品目录）；
        4. 更上层的目录（国家/类型/合集）**不再作为搜索词**，
           只允许补充年份、季号这类结构化信息。

        视频文件名在 `_context_entries` 里参与（文件名的片名优先级最高，
        由 parse_name 从文件名解析，合并时不会覆盖已确定的片名）。
        """
        current_name = mr.item.name
        base = parse_name(current_name, is_dir=mr.item.is_dir,
                          parent_season=mr.root_season)
        # 「特别篇」「特别篇系列」「Specials」只是第 0 季的容器目录，
        # 本身不是片名：当成片名去搜会命中「万圣街特别篇」这类无关条目，
        # 而且会让父目录里的 [tmdbid-xxxx] 被 ID 校验过滤掉。
        current_generic = (_is_generic_dir(current_name) or
                           is_specials_dir(current_name) or
                           _is_version_desc_dir(current_name))
        # “S1替换双语字幕”是季目录+说明；“S1东离剑游记”虽然也带 S1，
        # 但后缀是真正的片名，要保留。只有后缀全是说明时才清空。
        season_desc = is_season_dir(current_name) and \
            _is_season_description(base)
        own_title_ok = bool(
            base.title and _usable_query(base.title) and
            not current_generic and
            not is_part_dir(current_name) and
            not is_subs_dir(current_name) and
            not season_desc)
        if not own_title_ok:
            base.title = ""
            queries: list[str] = []
        else:
            queries = [
                q.strip() for q in base.queries if _usable_query(q)]
        title = base.title
        year = base.year
        season = base.season if base.season is not None else mr.root_season

        # 已经拿到片名就不再向上找；只有“当前目录没有片名”时才逐级向上。
        # 找到片名后立刻停止，避免把上级分类名当成搜索词。
        for name in self._ancestor_names(mr):
            ap = parse_name(name, is_dir=True)
            ap_title = ap.title if _usable_query(ap.title) else ""
            # 没有片名的合集/分区目录直接跳过，不能只拿它的年份/季号，
            # 更不能把它的名字混进搜索词。
            if not ap_title:
                # 仍然允许这类目录补充年份/季号（它们是结构化信息，不是名字）
                if year is None:
                    year = ap.year
                if season is None:
                    season = ap.season
                continue
            if not title:
                # 当前目录没有片名：用这一级（通常是作品目录）的名字
                title = ap_title
                queries = [q.strip() for q in ap.queries
                           if _usable_query(q)]
                if year is None:
                    year = ap.year
                if season is None:
                    season = ap.season
                # 拿到片名即停止向上，上层是国家/类型等分类，不能再当搜索词
                break
            if titles_agree(ap_title, title):
                # 与片名一致的上一级（例如作品目录的别名）补进搜索词
                for q in ap.queries:
                    q = q.strip()
                    if _usable_query(q) and q not in queries:
                        queries.append(q)
                if year is None:
                    year = ap.year
                if season is None:
                    season = ap.season
                continue
            # 与片名不一致：只可能是分类/合集，只补结构化信息
            if year is None:
                year = ap.year
            if season is None:
                season = ap.season
        base.title = title
        base.queries = queries
        base.year = year
        base.season = season
        return base

    @staticmethod
    def _looks_like_release_tag(text: str) -> bool:
        """目录名里的纯规格标记，不能当成英文片名。"""
        t = (text or "").strip()
        if not t:
            return True
        return bool(re.fullmatch(
            r"(?i)(?:bd(?:rip|remux|mv|iso)?|bd-?remux|web-?dl|webrip|"
            r"blu-?ray|uhd|4k|8k|\d{3,4}p|hdr(?:10)?|dolby|dv|"
            r"hevc|avc|x26[45]|h\.?26[45]|10bit|8bit|aac|ac3|eac3|flac|"
            r"dts(?:-hd)?|truehd|atmos|opus|mp3|chs|cht|jpn?|eng?|gb|"
            r"big5|简体|繁体|简繁|双语|中字|内封|外挂|无字)", t))

    def _local_names(self, mr: MediaRoot, folder_parsed: Optional[ParsedName],
                     parsed: Optional[ParsedName],
                     entries: list[FileEntry]) -> dict:
        """从原始目录/文件名里提取中文、日文、英文名。

        这部分完全离线：只要原目录已经写了中文名 + 日/英文名，命名时
        就直接使用，不再去 Bangumi/IMDb/TMDB 取第二段名称。
        """
        zh = ""
        for t in ((parsed.title if parsed else ""),
                  (folder_parsed.title if folder_parsed else "")):
            t = (t or "").strip()
            if (t and not _is_meaningless_title(t) and not has_kana(t)
                    and re.search(r"[㐀-鿿]", t)):
                zh = t
                break

        texts: list[str] = []

        def add(values):
            for v in values or []:
                v = (v or "").strip()
                if v and v not in texts:
                    texts.append(v)
                # “不死者之王 Overlord”是一个完整搜索词，但命名时仍需
                # 拆出英文名；否则会丢掉本地已有的 Overlord，改用联网日文名。
                if v and re.search(r"[㐀-鿿]", v) and \
                        re.search(r"[A-Za-z]", v):
                    for alias in extract_latin_aliases(v):
                        alias = alias.strip(" .-_")
                        if alias and alias not in texts:
                            texts.append(alias)

        if folder_parsed:
            add(folder_parsed.queries)
        if parsed:
            add(parsed.queries)
        # 上级目录只加入与本地主标题一致的那一级；否则
        # “其他布袋戏（全系列）/布袋戏系列”会被当成日文/英文
        # 别名写进文件夹名。当前目录自己的词已由 folder_parsed 带入。
        anchor = (zh or (parsed.title if parsed else "") or
                  (folder_parsed.title if folder_parsed else "")).strip()
        for name in self._ancestor_names(mr):
            ap = parse_name(name, is_dir=True)
            if not _usable_query(ap.title):
                continue
            if anchor and not titles_agree(ap.title, anchor):
                continue
            add(ap.queries)
            if not anchor:
                anchor = ap.title
        # 有些发布把双语名放在文件名里；但只接受和本地主标题对得上
        # 的文件名，不能让季目录里混进的另一部剧成为文件夹英文名。
        for e in [x for x in entries if x.is_video][:3]:
            if anchor and e.parsed.title and \
                    not titles_agree(e.parsed.title, anchor):
                continue
            add(e.parsed.queries)

        jp = jp_kanji = en = ""
        nz = norm_title(zh)
        for t in texts:
            t = sanitize_name(t, 120)
            if not t or _is_meaningless_title(t) or \
                    self._looks_like_release_tag(t):
                continue
            nt = norm_title(t)
            if nz and nt == nz:
                continue
            if has_kana(t) and len(t) >= 2:
                if not jp:
                    jp = t
            elif re.search(r"[㐀-鿿]", t) and \
                    not re.search(r"[A-Za-z]", t):
                # 纯汉字别名：可能是日文原名（如 進撃の巨人 之外的汉字标题）
                if not jp_kanji:
                    jp_kanji = t
            elif (re.search(r"[A-Za-z]{2,}", t) and not has_kana(t) and
                  not re.search(r"[㐀-鿿]", t)):
                if not en:
                    en = t

        year = None
        for src in (parsed, folder_parsed):
            if src and src.year:
                year = src.year
                break
        if year is None:
            for e in entries:
                if anchor and e.parsed.title and \
                        not titles_agree(e.parsed.title, anchor):
                    continue
                if e.parsed.year:
                    year = e.parsed.year
                    break
        imdb, tmdb = self._existing_ids(mr, entries, anchor)
        return {"zh": zh, "jp": jp, "jp_kanji": jp_kanji, "en": en,
                "year": year, "imdb": imdb, "tmdb": tmdb}

    def _assign_numbering(self, videos: list[FileEntry],
                          context_title: str) -> bool:
        """把 00001.m2ts 这类原盘编号识别成 S01E01…，而不是当成电影。

        绝大多数文件是带前导零的编号、且已知片名时启用；混在里面的
        menu/SP/NCOP 等花絮仍按原逻辑跳过，不会被硬塞成某一集。
        """
        if not context_title or len(videos) < 2:
            return False
        rows: list[tuple[int, FileEntry]] = []
        extras: list[FileEntry] = []
        for e in videos:
            stem = e.item.stem.strip()
            if RE_NUMBERING_STEM.match(stem):
                rows.append((int(stem), e))
            else:
                extras.append(e)
        # 其余文件必须是 menu/SP 这类没有片名的花絮，否则不启用编号模式
        if extras and any(not _is_meaningless_title(o.parsed.title)
                          for o in extras):
            return False
        if len(rows) < 2 or len(extras) > max(2, int(len(videos) * 0.2)):
            return False

        # 00000 常常是菜单/预告：明显小于正片时跳过
        if len(rows) > 2:
            sizes = sorted(e.item.size for _, e in rows if e.item.size > 0)
            median = sizes[len(sizes) // 2] if sizes else 0
            kept = []
            for n, e in rows:
                if n == 0 and e.item.size and median and \
                        e.item.size < median * 0.5:
                    e.parsed.episode = None
                    continue
                kept.append((n, e))
            rows = kept
        if len(rows) < 2:
            return False

        nums = [n for n, _ in rows]
        if len(set(nums)) == len(nums):
            # 00000 开头说明是 0 基编号，整体后移一位
            shift = 1 if min(nums) == 0 else 0
            for n, e in rows:
                ep = n + shift
                if ep <= 0:
                    continue
                e.parsed.episode = ep
                e.parsed.title = ""
        else:
            # 多张 Disc 都从 00001 开始：按目录/文件名顺序连续编号
            ordered = sorted(rows, key=lambda r: (
                _natural_key(r[1].container.name if r[1].container else ""),
                _natural_key(r[1].item.name)))
            for idx, (_, e) in enumerate(ordered, 1):
                e.parsed.episode = idx
                e.parsed.title = ""
        return True

    # ------------------------------------------------------------ 主入口
    def analyze(self, client, roots: list[P115Item],
                progress: Optional[Callable[[int, int, str], None]] = None,
                trace: Optional[Callable[[PlanItem], None]] = None
                ) -> list[PlanItem]:
        if progress:
            progress(0, 0, "正在扫描目录…")
        media_roots: list[MediaRoot] = []
        for r in roots:
            if not r.is_dir:
                # 用户直接选了文件：当成一个只含该文件的目录处理
                e = FileEntry(item=r, parsed=parse_name(r.name))
                media_roots.append(MediaRoot(item=r, entries=[e]))
                continue
            # 核心规则：本软件改的是视频文件名，视频改了才顺道改字幕。
            # 用户选中的目录如果**整棵子树里一个视频都没有**，
            # 就直接忽略——不管它叫什么名字（ass/sup/Season 02/随便起的），
            # 不参与搜索、不生成任务。
            try:
                probe = self._list(client, r.fid)
            except Exception as e:      # noqa: BLE001
                self.log(f"读取目录失败：{r.name}：{e}")
                continue
            has_video = any(c.is_video for c in probe)
            if not has_video:
                # 再看一层子目录：Season 01/ 这类视频可能在子目录里
                for c in probe:
                    if not c.is_dir:
                        continue
                    try:
                        kids = self._list(client, c.fid)
                    except Exception:      # noqa: BLE001
                        continue
                    if any(k.is_video for k in kids):
                        has_video = True
                        break
            if not has_video:
                self.log(f"已忽略「{r.name}」：整个目录里没有视频文件，"
                         "不需要改名。")
                continue
            media_roots += self._discover(client, r)

        plans: list[PlanItem] = []
        total = max(1, len(media_roots))
        if progress:
            progress(0, total, "正在准备分析…")
        for idx, mr in enumerate(media_roots, 1):
            if progress:
                progress(idx - 1, total,
                         f"正在分析：{mr.item.name}（读取目录/联网查询）")
            built: list[PlanItem] = []
            try:
                built = self._build_plans(client, mr)
                plans += built
            except Exception as e:
                self.log(f"分析失败：{mr.item.name}：{e}")
                p = PlanItem(item=mr.item, media_type="unknown",
                             parsed=parse_name(mr.item.name, is_dir=mr.item.is_dir))
                p.status = "error"
                p.note = f"分析失败：{e}"
                p.selected = False
                plans.append(p)
                built = [p]
            if trace:
                for p in built:
                    try:
                        trace(p)
                    except Exception as e:
                        self.log(f"搜索诊断记录失败：{e}")
            if progress:
                progress(idx, total, f"已分析：{mr.item.name}")
        self._apply_folder_versions(plans)
        try:
            self.metadata.save_cache()
        except Exception:
            pass
        return plans

    # ------------------------------------------------------------ 版本目录
    @staticmethod
    def _version_identity(plan: PlanItem) -> tuple[str, str]:
        ident = plan.identity
        if ident.tmdb_id:
            return "tmdb", ident.tmdb_id
        if ident.imdb_id:
            return "imdb", ident.imdb_id
        return "", ""

    @staticmethod
    def _plan_videos(plan: PlanItem) -> list[FileEntry]:
        return [e for e in ((plan.context or {}).get("entries") or [])
                if e.is_video]

    def _version_group_key(self, plan: PlanItem) -> Optional[tuple]:
        if not plan.rename_root or plan.status in ("error", "skip"):
            return None
        if (plan.context or {}).get("is_container"):
            return None
        kind, sid = self._version_identity(plan)
        if not sid:
            return None
        if plan.media_type == "series":
            if not plan.seasons or not plan.episodes:
                return None
            # 只有季集集合完全一致，才认定为同一部剧的不同版本；
            # S01 与 S02 这种不同季的目录不能标成 V2。
            return ("series", kind, sid, tuple(plan.seasons),
                    tuple(plan.episodes))
        if plan.media_type == "movie":
            count = len(self._plan_videos(plan))
            if count <= 0:
                return None
            return ("movie", kind, sid, count)
        return None

    @staticmethod
    def _append_note(plan: PlanItem, note: str) -> None:
        parts = [x for x in (plan.note.split("；") if plan.note else []) if x]
        if note not in parts:
            parts.append(note)
        plan.note = "；".join(dict.fromkeys(parts))

    @staticmethod
    def _mark(plan: PlanItem, result: "qc.QcResult") -> None:
        """记录一条结构化检查结果，并按严重度更新 status。

        - 原来“自动”的任务遇到警告/阻断 → 需确认；
        - 已经“跳过”的保持跳过（没有可改名项），但原因仍会记录。
        """
        if result.code not in plan.qc_codes:
            plan.qc_codes.append(result.code)
        if plan.status == "auto" and result.severity in (qc.WARN, qc.BLOCK):
            plan.status = "review"
        if result.message and result.message not in (plan.note or ""):
            Planner._append_note(plan, result.message)

    def _apply_folder_versions(self, plans: list[PlanItem]) -> None:
        """同一部剧/电影的多个版本目录：主目录原名，额外目录标 V2/V3。

        视频文件仍按正常规则命名；版本号只加在文件夹名里、ID 之前。
        """
        groups: dict[tuple, list[PlanItem]] = {}
        for p in plans:
            key = self._version_group_key(p)
            if key:
                groups.setdefault(key, []).append(p)
        for group in groups.values():
            if len(group) < 2:
                continue
            if len({p.item.fid for p in group}) != len(group):
                continue
            # 已经有 V2/V3 的目录不抢主版本；只从没有版本号的分组里选主版本。
            plain = [p for p in group
                     if self._existing_folder_version(p.item.name) <= 1]
            if not plain:
                continue

            def size_of(p: PlanItem) -> int:
                return sum(int(getattr(e.item, "size", 0) or 0)
                           for e in self._plan_videos(p))

            primary = sorted(
                plain, key=lambda p: (-p.confidence, -size_of(p),
                                      p.item.name.casefold()))[0]
            extras = [p for p in group if p is not primary]
            extras.sort(key=lambda p: (
                self._existing_folder_version(p.item.name) <= 1,
                -p.confidence, -size_of(p), p.item.name.casefold()))
            used = {1}
            assigned: dict[str, int] = {}
            for p in extras:
                number = self._existing_folder_version(p.item.name)
                if number <= 1 or number in used:
                    number = 2
                    while number in used:
                        number += 1
                used.add(number)
                assigned[p.item.fid] = number

            self._append_note(
                primary,
                f"检测到 {len(group)} 个同片版本目录；本目录作为主版本，"
                "其余标记 V2/V3，视频文件保持正常命名。")
            for p in [primary] + extras:
                number = assigned.get(p.item.fid, 0)
                if number:
                    p.folder_version = number
                    self._append_note(
                        p,
                        f"同片额外版本目录，文件夹在 ID 前标记 V{number}"
                        f"（主版本：{primary.item.name}）；视频文件保持正常命名。")
                try:
                    self.rebuild(p)
                except Exception as e:
                    self.log(f"版本目录重建失败：{p.item.name}：{e}")

    # ------------------------------------------------------------ 分组
    def _build_plans(self, client, mr: MediaRoot) -> list[PlanItem]:
        if mr.unsupported:
            return [self._bdmv_plan(mr)]
        videos = mr.videos
        # 没有视频 = 不需要改名，也不参与任何搜索。
        # 按内容判断而不是按名字：文件夹名千奇百怪（ass / sup /
        # 随便起的名），只要里面没有视频就一律忽略。
        if not videos:
            if mr.item.is_dir and mr.entries:
                self.log(f"已跳过「{mr.item.name}」：其中没有视频文件，"
                         "不需要改名。")
            return []

        # 当前文件夹名 + 上级文件夹名一起参与识别
        folder_parsed = self._context_parsed(mr)
        folder_title = folder_parsed.title
        # 00001.m2ts / 00002.m2ts 这类原盘文件：按编号补出集数
        self._assign_numbering(videos, folder_title)
        titles = [e.parsed.title for e in videos
                  if e.parsed.title and not _is_meaningless_title(e.parsed.title)]
        distinct = {norm_title(t) for t in titles if norm_title(t)}
        episodic = [e for e in videos if e.parsed.episode is not None]

        generic = _is_generic_dir(mr.item.name) if mr.item.is_dir else False
        # 剧集根目录里同时放了季目录和电影（例如 Overlord 的 S01-S04
        # 加一个剧场版 ISO）时，先把季目录合成一部剧，再把根目录里
        # 独立电影文件单独列出来；不能因为有 ISO 就把整个根目录当电影。
        season_entries = [e for e in videos if e.folder_season is not None]
        if mr.season_dirs and season_entries and \
                not is_season_dir(mr.item.name) and \
                not is_part_dir(mr.item.name):
            return self._seasoned_root_plans(
                client, mr, videos, season_entries, folder_parsed, generic)

        container = False
        if len(videos) > 1:
            if generic:
                container = True
            elif len(distinct) >= 2 and len(episodic) < max(2, int(len(videos) * 0.6)):
                container = True
            elif len(distinct) >= 2 and folder_title and \
                    not any(titles_agree(folder_title, t) for t in distinct):
                # 目录名是“某某”而文件是“某某 第X季”“某某 OVA”这类
                # 同一部剧的变体时，它仍是一部剧的目录，不能当成多剧合集；
                # 否则文件夹会因为“文件级标题不一致”而被判成认不得。
                container = not episodic or any(
                    titles_agree(folder_title, t) for t in distinct)
        # 选中的目录本身是季目录/分卷目录时，不能把它当成剧集根目录改名
        if mr.item.is_dir and (is_season_dir(mr.item.name) or is_part_dir(mr.item.name)):
            container = True

        if container and len(distinct) >= 2:
            plans: list[PlanItem] = []
            groups: dict[str, list[FileEntry]] = {}
            for e in videos:
                # 特别篇（S00Exx）的文件名里往往直接写着单集副标题
                # （例：「S00E16 關於「沙漠的パスタ大作戦」Youjo Senki - …
                # 」，解析出的 title 与正片完全不同）。这类文件必须按
                # 目录标题归组，否则会被当成「另一部作品」而漏掉。
                is_special = (e.parsed.season == 0 or
                              e.folder_season == 0)
                if is_special:
                    key = norm_title(strip_season_markers(
                        folder_title)) or "unknown"
                else:
                    key = (norm_title(e.parsed.title) or
                           norm_title(strip_season_markers(folder_title)) or
                           "unknown")
                groups.setdefault(key, []).append(e)
            # 同一部剧的季号变体（“X”与“X 第二季”/“X 第四季”）只是
            # 文件名写法不同，按标题分组会把文件夹拆散；这里合并成一组。
            merged: dict[str, list[FileEntry]] = {}
            for key, group in groups.items():
                base = norm_title(strip_season_markers(key))
                target = next((k for k in merged
                               if norm_title(strip_season_markers(k)) == base),
                              None)
                if target is None:
                    merged[key] = list(group)
                else:
                    merged[target].extend(group)
            groups = merged
            # 目录名是中文、文件里写日文别名时（例如
            # “女子落语 [じょしらく]”里的“じょしらく S01E01”），
            # 不能因为中文字面不同就把整个目录当成合集。只要有一组
            # 集数文件能和目录的中文名/别名对上，这一组仍然代表
            # 当前剧集目录，文件夹要参与改名；OVA/其他组继续单独列出。
            folder_anchors = [folder_title] + [
                q for q in folder_parsed.queries
                if _usable_query(q)]
            folder_anchors = list(dict.fromkeys(
                a for a in folder_anchors if a))

            def same_as_folder(text: str) -> bool:
                nt = norm_title(text)
                if not nt:
                    return False
                for anchor in folder_anchors:
                    na = norm_title(anchor)
                    if na and (nt == na or titles_agree(text, anchor)):
                        return True
                return False

            root_group = ""
            for key, group in groups.items():
                if same_as_folder(key) and any(
                        e.parsed.episode is not None for e in group):
                    root_group = key
                    break
            if not root_group and not generic and \
                    not is_season_dir(mr.item.name) and \
                    not is_part_dir(mr.item.name):
                # 目录没有写日文别名时，中文目录名和日文文件名也可能
                # 只是翻译关系。这里只有一个成组的集数标题（其余是
                # OVA/花絮），就把这一组当作当前剧集，文件夹正常改名。
                episodic_groups = [
                    (key, group) for key, group in groups.items()
                    if any(e.parsed.episode is not None for e in group)]
                if len(episodic_groups) == 1:
                    key, group = episodic_groups[0]
                    if sum(1 for e in group
                           if e.parsed.episode is not None) >= 2:
                        root_group = key
            for key, group in groups.items():
                if any(e.parsed.episode is not None for e in group):
                    rename_root = key == root_group
                    p = self._series_plan(
                        client, mr, group, folder_parsed,
                        rename_root=rename_root,
                        is_container=not rename_root)
                else:
                    if len(group) == 1:
                        p = self._movie_plan(client, mr, [group[0]],
                                             folder_parsed, rename_root=False)
                    else:
                        # 同一标题的多个版本
                        p = self._movie_plan(client, mr, group, folder_parsed,
                                             rename_root=False)
                if p:
                    plans.append(p)
            return plans

        if episodic:
            # 一个剧集目录。选中的是季目录/分卷目录时，文件里偶尔会混进
            # 别的片名（放错目录、字幕文件、合集残留）；不能因此把单个
            # 文件名当成整季的剧名去搜索。先按上级剧名搜，再由冲突校验
            # 决定是否标记“需确认”。真正的多片名容器仍然按文件分组。
            prefer_file_title = container and (
                len(distinct) >= 2 or
                not (is_season_dir(mr.item.name) or
                     is_part_dir(mr.item.name)))
            rename_root = not container and not generic
            p = self._series_plan(
                client, mr, videos, folder_parsed,
                rename_root=rename_root, is_container=prefer_file_title)
            return [p] if p else []

        # 没有集数：电影
        if len(distinct) >= 2 and not generic:
            plans = []
            groups: dict[str, list[FileEntry]] = {}
            for e in videos:
                groups.setdefault(norm_title(e.parsed.title) or "unknown", []).append(e)
            for group in groups.values():
                p = self._movie_plan(client, mr, group, folder_parsed,
                                     rename_root=False)
                if p:
                    plans.append(p)
            return plans
        rename_root = not container and not generic and len(videos) >= 1
        p = self._movie_plan(client, mr, videos, folder_parsed,
                             rename_root=rename_root)
        return [p] if p else []

    @staticmethod
    def _is_root_movie_extra(entry: FileEntry) -> bool:
        """剧集根目录里独立存在的电影文件（ISO/剧场版），不是花絮。"""
        if entry.parsed.episode is not None or \
                entry.parsed.season is not None:
            return False
        title = entry.parsed.title or ""
        if re.search(r"(?i)\b(?:NCOP|NCED|PV|CM|MENU|TRAILER)\b", title):
            return False
        if entry.item.ext.lower() == ".iso":
            return True
        return bool(re.search(r"(?i)\bMOVIE\b|剧场版|映画|电影", title))

    def _seasoned_root_plans(self, client, mr: MediaRoot,
                             videos: list[FileEntry],
                             season_entries: list[FileEntry],
                             folder_parsed: ParsedName,
                             generic: bool) -> list[PlanItem]:
        """根目录同时有季目录和独立电影时，拆成剧集 + 电影任务。"""
        plans: list[PlanItem] = []
        rename_root = not generic and not is_season_dir(mr.item.name)
        # 根目录直属的剧集视频也要并入 series：以前只给 season_entries，
        # 根目录里的正片会被完全丢弃（既不在季目录、也不算电影）。
        root_series_entries = [
            e for e in videos
            if e.folder_season is None
            and not self._is_root_movie_extra(e)
            and e.parsed.episode is not None]
        series_entries = list(season_entries) + root_series_entries
        series = self._series_plan(client, mr, series_entries, folder_parsed,
                                   rename_root=rename_root,
                                   is_container=False)
        if series:
            plans.append(series)

        # 已经在 series 里的文件不再重复进入电影分组
        _in_series = {e.item.fid for e in root_series_entries}
        extras = [e for e in videos
                  if e.folder_season is None
                  and self._is_root_movie_extra(e)
                  and e.item.fid not in _in_series]
        groups: dict[str, list[FileEntry]] = {}
        for e in extras:
            key = norm_title(e.parsed.title) or e.item.stem
            groups.setdefault(key, []).append(e)
        movie_plans: list[PlanItem] = []
        for group in groups.values():
            p = self._movie_plan(client, mr, group, folder_parsed,
                                 rename_root=False)
            if p:
                movie_plans.append(p)
        if series and movie_plans:
            series.note = "；".join(dict.fromkeys(
                [n for n in (series.note.split("；") if series.note else []) if n] +
                [f"根目录另有 {len(movie_plans)} 个电影文件，已单独列出。"]))
        plans += movie_plans
        return plans

    # ------------------------------------------------------------ 搜索词
    def _search_parsed(self, mr: MediaRoot, entries: list[FileEntry],
                       folder_parsed: ParsedName,
                       prefer_file_title: bool = False) -> ParsedName:
        folder_title = folder_parsed.title
        # 只有视频文件能提供片名/搜索词。字幕、音轨、NFO 的文件名
        # （例如 “Friends.S01E01.chs.ass”）绝不能把整部剧带偏。
        video_entries = [e for e in entries if e.is_video]
        title_entries = video_entries or entries
        # 00001、00002 这种文件只是序号，不能当片名参与搜索
        file_titles = [e.parsed.title for e in title_entries
                       if e.parsed.title and
                       not _is_meaningless_title(e.parsed.title)]
        counts = Counter(file_titles)
        common_file_title = counts.most_common(1)[0][0] if counts else ""

        # 目录名被识别为“动画/Season 01”时，folder_title 来自上级目录；
        # 这时只要文件名没有有效片名，就用上级目录名。
        # 一个“电影库/电视剧库”目录（如 1、国内）里有多个片名时，
        # 必须用文件自己的片名，不能把库目录当电影名。
        # 片名只能来自“文件 → 当前目录 → 逐级向上”这条链路，
        # 上层分类目录（国家/类型）绝不参与命名与搜索。
        if prefer_file_title and common_file_title:
            title, title_from = common_file_title, "视频文件名"
        elif common_file_title and (
                not folder_title or
                _is_generic_dir(mr.item.name)):
            title, title_from = common_file_title, "视频文件名"
        elif folder_title:
            title, title_from = folder_title, "当前文件夹名"
        else:
            title, title_from = common_file_title, "视频文件名"
        if title:
            self.log(f"片名取自{title_from}：{title}")

        # 搜索词只围绕这个片名生成：链路里其它层级（国家/类型/合集）
        # 一律不进搜索词，这正是“不再拿无关词去搜”的关键。
        # 但同一作品的别名（中文名/英文名/日文名）要保留——
        # 「[末日后酒店][Apocalypse Hotel][アポカリプスホテル]」这类
        # 多语言并列目录名，能让各来源都搜得到。
        extra: list[str] = []
        if not prefer_file_title:
            extra.extend(folder_parsed.queries or [])
        for e in title_entries:
            for q in (e.parsed.queries or []):
                q = str(q or "").strip()
                # 纯编号文件名（00001 / 01.m2ts）不能当搜索词
                if not q or _is_meaningless_title(q):
                    continue
                extra.append(q)
        # 「[末日后酒店][Apocalypse Hotel][アポカリプスホテル]」这种
        # 同一条目录名里并列的多语言名，都是这部作品的别名。
        parallel = _parallel_aliases(mr.item.name)
        queries: list[str] = []
        if _usable_query(title):
            queries.append(title)
        anchor_ok = _usable_query(title)
        for q in extra:
            q = (q or "").strip()
            if not _usable_query(q) or q in queries:
                continue
            if q in parallel:
                # 同一目录名里并列出现 → 肯定是别名
                queries.append(q)
                continue
            if anchor_ok and not _titles_related(q, title):
                # 与片名无关的词（上层分类/合集名/混进来的别的剧）丢弃
                continue
            queries.append(q)

        # 季目录里如果所有有意义的视频文件名都和上级剧名对不上，
        # 说明本地层级本身可能有问题（放错目录/多部剧混放）。此时仍
        # 按目录锚点搜索，但把冲突标题带给 _series_plan 做二次校验。
        conflict_titles: list[str] = []
        if not prefer_file_title and anchor_ok:
            current_is_season = (looks_like_season_dir(mr.item.name) or
                                 is_part_dir(mr.item.name))
            conflict_entries = [
                e for e in title_entries
                if current_is_season or (
                    e.container is not None and
                    (looks_like_season_dir(e.container.name) or
                     is_part_dir(e.container.name)))]
            if conflict_entries:
                # 目录自己的中英混合别名也算锚点：
                # “不死者之王 Overlord”能支持文件名里的 Overlord，
                # 但不能支持 Friends。
                anchor_names = [title] + [
                    q for q in folder_parsed.queries
                    if _usable_query(q) and q not in (title,)]
                meaningful = Counter(
                    e.parsed.title for e in conflict_entries
                    if e.parsed.title and _usable_query(e.parsed.title))
                for t, _count in meaningful.most_common():
                    if not any(titles_agree(t, a) for a in anchor_names):
                        conflict_titles.append(t)
                conflict_titles = conflict_titles[:4]

        year = None if prefer_file_title else folder_parsed.year
        if year is None:
            for e in title_entries:
                # 和片名对不上的文件（例如季目录里混进的 Friends）不能
                # 把它的年份带进搜索，否则 1994 会把结果拉向另一部剧。
                if anchor_ok and e.parsed.title and \
                        not titles_agree(e.parsed.title, title):
                    continue
                if e.parsed.year:
                    year = e.parsed.year
                    break
        season = folder_parsed.season
        season_from_file = None
        if season is None:
            # 目录名没写 Sxx/第N季，但视频文件名是 S2E01 时，季号仍属于
            # 这部剧；交回 _series_plan，让 TMDB 季结构按实际季校验。
            # 只有季号一致的多数文件才采用，混季目录不硬套。
            file_seasons = Counter(
                e.parsed.season for e in title_entries
                if (not anchor_ok or not e.parsed.title or
                    titles_agree(e.parsed.title, title))
                and e.parsed.season and e.parsed.season > 0)
            if file_seasons:
                season_from_file = file_seasons.most_common(1)[0][0]
        # 路径链路里已经写明的编号：有它就不用做标题搜索了。
        chain_imdb, chain_tmdb = self._existing_ids(mr, entries, title)
        return ParsedName(raw=mr.item.name, title=title, queries=queries[:6],
                          year=year, season=season, is_episode=False,
                          ext="", warnings=[], conflict_titles=conflict_titles,
                          file_season=season_from_file,
                          imdb_id=chain_imdb, tmdb_id=chain_tmdb)

    @property
    def _current_entries(self):
        return getattr(self, "_entries_cache", [])

    @_current_entries.setter
    def _current_entries(self, value):
        self._entries_cache = list(value or [])

    def _match(self, parsed: ParsedName, media_type: str,
               category_hint: str = "") -> MatchResult:
        try:
            res = self.metadata.match(parsed, media_type, category_hint)
        except Exception as e:
            self.log(f"元数据搜索失败：{parsed.title}：{e}")
            return MatchResult()
        self._trace_match(parsed, res)

        # ① 完全没搜到：换用其它语言的名字再搜一轮
        #    中文名搜不到（译名不同、站点没收录）时，英文名往往能中。
        #    离线（测试）时不触发——那时「搜不到」是预期结果，
        #    再搜一次只会改变对象、让流程漂移。
        if (not res or not res.confidence) and \
                not getattr(self.metadata, "offline", False):
            alt = self._cross_language_retry(parsed, media_type,
                                             category_hint)
            if alt is not None:
                res = alt

        fixed = self._retry_with_file_title(parsed, media_type,
                                            category_hint, res)
        if fixed is not None:
            # 重搜已确认「新结果与备用片名一致」，不能再拿旧标题去校验，
            # 否则刚命中的正确条目会被自己的校验重新打回 review。
            return fixed
        self._verify_match_titles(parsed, res)
        return res

    def _cross_language_retry(self, parsed: ParsedName, media_type: str,
                              category_hint: str) -> "MatchResult | None":
        """主名搜不到时，用另一种语言的名字再搜一次。

        发布者的英文名/日文名与外网平台常不一致，只拿中文名搜会全空。
        这时换语言再试，往往能命中。

        触发前提（全部满足）：
          · 主名为空或第一轮完全没搜到
          · 本地还有**另一种语言**的名字（一边 CJK、一边拉丁）
          · 环境允许联网

        最多再试 2 个词，避免请求量暴涨。
        """
        import re as _re
        cjk = _re.compile(r"[\u3400-\u9fff\u3040-\u30ff]")
        lat = _re.compile(r"[A-Za-z]")

        title = (parsed.title or "").strip()
        if not title:
            return None
        main_is_cjk = bool(cjk.search(title))

        # 收集候选：queries + 视频文件名里的片名
        cands: list[str] = []
        for q in (parsed.queries or []):
            q = str(q or "").strip()
            if q and q != title:
                cands.append(q)
        try:
            for e in (self._current_entries or []):
                if not e.is_video:
                    continue
                t = str(getattr(e.parsed, "title", "") or "").strip()
                if t and t != title:
                    cands.append(t)
        except Exception:      # noqa: BLE001
            pass

        # 只留「与主名不同语言」的候选
        cross: list[str] = []
        for c in cands:
            if main_is_cjk and lat.search(c) and not cjk.search(c):
                cross.append(c)
            elif not main_is_cjk and cjk.search(c):
                cross.append(c)
        if not cross:
            return None

        seen: set[str] = set()
        tried = 0
        for alt in sorted(set(cross), key=len, reverse=True):
            key = alt.lower()
            if key in seen or len(alt) < 3:
                continue
            seen.add(key)
            if tried >= 2:
                break
            tried += 1
            try:
                probe = ParsedName(raw=alt, title=alt, queries=[alt],
                                   year=parsed.year, season=parsed.season)
                again = self.metadata.match(probe, media_type, category_hint)
            except Exception as e:      # noqa: BLE001
                self.log(f"[换语言重搜] 用「{alt}」失败：{e}")
                continue
            if again and again.confidence:
                again.notes.append(
                    f"「{title}」没有搜到结果，已改用另一种语言的名字"
                    f"「{alt}」重搜并命中。")
                self.log(f"[换语言重搜]「{title}」落空，改用「{alt}」命中。")
                self._trace_match(probe, again)
                return again
        return None

    def _retry_with_file_title(self, parsed: ParsedName, media_type: str,
                               category_hint: str,
                               res: MatchResult) -> "MatchResult | None":
        """匹配结果与本地片名不符时，换一个片名重搜一次。

        `parsed.local_titles` 是文件名里出现的片名（比目录名可信：
        目录常常只写「S1」）。若结果与它们都对不上，就用其中最长的一个
        再搜一次，能搜到对得上的就用新的。
        """
        title = (parsed.title or "").strip()
        if not title or not res or not res.confidence:
            return None
        titles = [t for t in self._match_titles(res) if t]
        if not titles or any(titles_agree(title, t) for t in titles):
            return None      # 名称对得上，不用重搜

        # 候选来源 1：本条解析结果里带的文件名片名（最可信）
        candidates: list[str] = []
        def _usable(cand: str) -> bool:
            """能否作为「换一个词重搜」的候选。

            只排除与 title 完全相同的。不能用 titles_agree 过滤——
            「关于我转生… 転生したらスライムだった件」与
            「転生したらスライムだった件」是包含关系，titles_agree 判 True，
            但后者才是真正的作品名，用它搜才命中正传。
            """
            c = str(cand or "").strip()
            return bool(c) and c != title and len(c) >= 2

        for t in (getattr(parsed, "local_titles", None) or []):
            if _usable(t):
                candidates.append(t)
        # 目录层的其它写法
        for q in (parsed.queries or []):
            if _usable(q):
                candidates.append(q)
        # 视频文件名里的片名（最可信：目录名可能只有「S1」，
        # 而文件名通常写着完整作品名）
        try:
            for e in (self._current_entries or []):
                if not e.is_video:
                    continue
                if _usable(getattr(e.parsed, "title", "")):
                    candidates.append(str(e.parsed.title).strip())
        except Exception:      # noqa: BLE001
            pass
        if not candidates:
            self.log(f"[标题校验] 本地「{title}」没有其它可用的片名候选，跳过重搜。")
            return None
        # 从长到短试，最多两次，避免请求过多
        candidates = sorted(set(candidates), key=len, reverse=True)[:2]
        for alt in candidates:
            try:
                probe = ParsedName(
                    raw=alt, title=alt, queries=[alt],
                    year=parsed.year, season=parsed.season)
                again = self.metadata.match(probe, media_type, category_hint)
            except Exception as e:      # noqa: BLE001
                self.log(f"[标题校验] 用「{alt}」重搜失败：{e}")
                continue
            if not again or not again.confidence:
                continue
            new_titles = [t for t in self._match_titles(again) if t]
            if any(titles_agree(alt, t) for t in new_titles):
                again.notes.append(
                    f"原匹配「{titles[0]}」与本地片名不符，"
                    f"已改用「{alt}」重搜并命中「{new_titles[0]}」。")
                self.log(f"[标题校验] 用「{alt}」重搜命中「{new_titles[0]}」，"
                         f"已替换原结果。")
                return again
            self._trace_match(probe, again)
        return None

    def _verify_match_titles(self, parsed: ParsedName,
                             res: MatchResult) -> None:
        """核对匹配结果的标题与本地片名是否对得上。

        元数据站点常把外传/续作/同名作品排在前面：
            《転生したらスライムだった件》（正传）
            《転スラ日記》（外传）
        本地叫正传，返回的却是外传——这种情况必须降级成「需确认」，
        不能让程序拿着外传的标题去改正传的文件名。
        """
        local = (parsed.title or "").strip()
        if not local or not res or not res.confidence:
            return
        titles = [t for t in self._match_titles(res) if t]
        if not titles:
            return
        # 任何一个名称/别名与本地对得上，就认为没错配
        for t in titles:
            if titles_agree(local, t):
                return
        # 全都对不上：压到阈值以下，强制人工确认
        old = res.confidence
        res.confidence = min(old, 0.30)
        got = " / ".join(titles[:3])
        res.notes.append(
            f"匹配到的条目与本地片名不一致：本地「{local}」，"
            f"匹配「{got}」。可能命中了外传/同名作品，请手动核对。")
        self.log(
            f"[标题校验] 本地「{local}」与匹配结果「{got}」不一致，"
            f"置信度 {old * 100:.0f}% → 30%，已标记需确认。")

    @staticmethod
    def _cand_brief(cand: Optional[Candidate]) -> str:
        if not cand:
            return "无"
        sid = cand.sid or "?"
        year = cand.year or "?"
        return f"{cand.title}｜{year}｜{sid}｜{cand.score:.2f}"

    def _trace_match(self, parsed: ParsedName, res: MatchResult) -> None:
        """把这次自动搜索的关键信息记进备注，方便对照排查错配。

        只记“用了哪些词、各来源选了什么、综合置信度多少”，候选过多时
        只取各来源第一名，避免备注变成长日志。
        """
        if getattr(res, "trace", ""):
            return    # ID/NFO 锚点等不走标题搜索，不需要重复记录
        parts = [f"搜索词 {' / '.join(parsed.queries[:3]) or '无'}"]
        for source, cand in (("豆瓣", res.douban), ("Bangumi", res.bangumi),
                             ("IMDb", res.imdb), ("TMDB", res.tmdb)):
            parts.append(f"{source} {self._cand_brief(cand)}")
        parts.append(f"置信度 {res.confidence * 100:.0f}%")
        res.trace = "；".join(parts)

    @staticmethod
    def _match_titles(match: MatchResult) -> list[str]:
        """收集匹配结果里所有可用来核对本地标题的名称/别名。"""
        titles: list[str] = []

        def add(value):
            value = str(value or "").strip()
            if value and value not in titles:
                titles.append(value)

        add(match.title_zh)
        add(match.title_original)
        add(match.series_title)
        add(match.series_original_title)
        for cand in (match.douban, match.bangumi, match.imdb, match.tmdb):
            if not cand:
                continue
            add(cand.title)
            add(cand.original_title)
            extra = cand.extra if isinstance(cand.extra, dict) else {}
            for alias in (extra.get("aliases") or []):
                add(alias)
        return titles

    def _season_conflict_note(self, parsed: ParsedName, match: MatchResult,
                              id_anchored: bool = False) -> str:
        """季目录的本地标题与视频文件名冲突时，阻止无根据的自动改名。"""
        if id_anchored or not parsed.conflict_titles:
            return ""
        cand_titles = self._match_titles(match)
        bad = [t for t in parsed.conflict_titles
               if not any(titles_agree(t, c) for c in cand_titles)]
        # 匹配结果还必须支持目录锚点；否则即使它支持了文件里的另一部剧，
        # 也只是把“无关关键词”换了个方向。
        title_ok = any(titles_agree(parsed.title, c) for c in cand_titles)
        if not bad and title_ok:
            return ""
        shown = "、".join(parsed.conflict_titles[:3])
        return (f"季目录里的视频文件名（{shown}）与上级剧名不一致，"
                "已暂停自动改名；请核对目录，或右键任务手动搜索。")

    def _match_by_ids(self, parsed: ParsedName, media_type: str,
                      imdb_id: str, tmdb_id: str,
                      fallback_title: str = "") -> Optional[MatchResult]:
        """原目录/文件名已有 ID 时，按 ID 解析，避免标题搜索匹配错。"""
        if not (imdb_id or tmdb_id):
            return None
        fn = getattr(self.metadata, "match_by_ids", None)
        if not fn:
            return None
        try:
            return fn(imdb_id, tmdb_id, media_type,
                      fallback_title or parsed.title)
        except Exception as e:
            self.log(f"按 ID 匹配失败：{imdb_id or tmdb_id}：{e}")
            return None

    @staticmethod
    def _path_category_hints(context: str) -> tuple[bool, bool, bool]:
        """从当前/上级目录名判断“动画区 / 电视剧区”。

        返回 (是否动画区, 是否电视剧区, 是否明确写着电视剧类词)。
        根目录“剧”只是泛剧集容器，里面也可能有动画；而“电视剧/日剧”
        是明确指向真人剧的强提示。
        """
        anime_words = ("动画", "动漫", "番剧", "新番", "日番",
                       "美漫", "美国动画", "美国动漫",
                       "anime", "animation")
        tv_words = ("电视剧", "剧集", "连续剧", "美剧", "英剧", "韩剧",
                    "日剧", "国产剧", "真人", "tv", "shows", "series")
        path_anime = False
        path_tv = False
        path_tv_strong = False
        for tok in (context or "").split():
            t = tok.strip().lower()
            if not t:
                continue
            if t in ("番", "动画", "动漫") or any(w in t for w in anime_words):
                path_anime = True
            if any(w in t for w in tv_words):
                path_tv = True
                path_tv_strong = True
            elif t == "剧":
                path_tv = True
        return path_anime, path_tv, path_tv_strong

    def _detect_category(self, media_type: str, match: MatchResult,
                         parsed: ParsedName, context: str = "") -> str:
        """分类：先按元数据判定，再用独立证据核实一遍。

        元数据可能匹配到错误条目（例如把《进击的巨人 学园》匹配成别的
        作品），一错就把分类带错。category_verify 用不依赖匹配结果的证据
        （假名、路径分区、元数据自洽性）交叉验证，冲突时以证据为准。
        """
        cat = self._detect_category_raw(media_type, match, parsed, context)
        if media_type == "movie" or not cat:
            return cat
        try:
            from .category_verify import collect_evidence, verify_category
            original = (getattr(match, "title_original", "") or
                        getattr(parsed, "title", "") or "")
            evidence = collect_evidence(
                parsed_title=getattr(parsed, "title", "") or "",
                context=context or "",
                original_title=original,
                country=getattr(match, "country", "") or "")
            cat, notes = verify_category(cat, evidence)
            for note in notes:
                if note not in match.notes:
                    match.notes.append(note)
        except Exception:      # noqa: BLE001
            # 核实是锦上添花，绝不能因为它让分析失败
            pass
        return cat

    def _detect_category_raw(self, media_type: str, match: MatchResult,
                             parsed: ParsedName, context: str = "") -> str:
        if media_type == "movie":
            return "movie"
        path_anime, path_tv, path_tv_strong = \
            self._path_category_hints(context)
        ctx = (context or "").lower()
        us_anime_path = any(
            k in ctx for k in ("美漫", "美国动画", "美国动漫")) or bool(
            re.search(r"(?<![A-Za-z])US(?:A)?[ ._\-]*(?:ANIMATION|ANIME)",
                      ctx, re.I))
        animation = bool(match.animation)
        for c in (match.tmdb, match.imdb, match.bangumi, match.douban):
            if c and isinstance(c.extra, dict) and c.extra.get("animation"):
                animation = True

        # 文件夹明确在“电视剧/剧集/日剧/美剧”下：不要再因为
        # 地区是日本或标题里有假名就归成日番。这是之前真人剧被
        # 分类成动画的主要原因。
        # 根目录只写“剧”时是弱提示：如果元数据明确是动画（TMDB
        # genre 16 / Bangumi 动画标签），仍按动画处理。
        if path_tv and not path_anime and (path_tv_strong or not animation):
            if path_tv_strong and animation:
                note = "所在文件夹是电视剧目录，但元数据标记为动画，请核对。"
                if note not in match.notes:
                    match.notes.append(note)
            return "tv"
        # 文件夹明确在“动画/动漫/番剧/日番”下，但元数据明确不是动画：
        # 动画目录里也可能放真人剧（日剧/国产剧），不能被目录名强行
        # 改成动画命名。日语/中文原名里带假名时仍按日番/动画处理，
        # 只有西文原名才放宽成电视剧；明确写着“美漫/美国动画”的目录除外。
        if path_anime and not path_tv and match.country and not animation \
                and not us_anime_path:
            loose_latin = us_anime_path or match.country in (
                "us", "uk", "ca", "west") or (
                match.country in ("jp", "cn") and
                re.search(r"[A-Za-z]{3,}", match.title_original or ""))
            if loose_latin:
                return "tv"
        if path_anime and not path_tv and us_anime_path:
            return "us_anime"
        # 文件夹明确在“动画/动漫/番剧/日番”下：按动画命名规则处理。
        if path_anime and not path_tv:
            if match.country == "jp":
                return "jp_anime"
            if match.country == "cn":
                return "cn_anime"
            # 美漫单独归类；目录明确写“美漫/美国动画”时也按美漫处理。
            if match.country == "us" and animation:
                return "us_anime"
            if match.country in ("uk", "ca", "west") and animation:
                return "west_anime"
            if has_kana(match.title_original or "") or \
                    has_kana(parsed.title or "") or has_kana(context):
                return "jp_anime"
            if re.search(r"[㐀-鿿]", match.title_zh or parsed.title or ""):
                return "cn_anime"
            if re.search(r"[A-Za-z]", match.title_original or parsed.title or ""):
                return "west_anime"
            return "jp_anime"

        # 地区优先于“目录里有日文假名”的兜底判断：
        # 欧美动画/电视剧的目录名里也常带日文别名，不能因此当成日番。
        if match.country == "jp":
            return "jp_anime" if animation else "tv"
        if match.country == "cn":
            return "cn_anime" if animation else "tv"
        orig = match.title_original or ""
        if match.country == "us":
            animation_hint = animation or path_anime or us_anime_path or any(
                k in context for k in ("动画", "动漫", "anime"))
            return "us_anime" if animation_hint else "tv"
        if match.country in ("uk", "ca", "west"):
            animation_hint = animation or path_anime or any(
                k in context for k in ("动画", "动漫", "anime"))
            return "west_anime" if animation_hint else "tv"
        if has_kana(orig) or has_kana(parsed.title or ""):
            return "jp_anime"
        if has_kana(context):
            # 主标题是英文/拉丁时，目录里的日文别名不足以判定日番
            main_is_latin = bool(re.search(
                r"[A-Za-z]", orig or match.title_zh or parsed.title or ""))
            if not main_is_latin:
                return "jp_anime"
        if "国产" in ctx:
            return "cn_anime"
        if any(k in ctx for k in ("日番", "新番", "番剧")):
            return "jp_anime"
        if us_anime_path:
            return "us_anime"
        # 没有地区信息时，英文原名 + 动画目录 → 欧美动画
        if (not match.country and
                re.search(r"[A-Za-z]", orig) and
                not has_kana(orig) and
                not re.search(r"[㐀-鿿]", orig) and
                any(k in context for k in ("动画", "动漫"))):
            return "west_anime"
        return "tv"

    @staticmethod
    def _nfo_priority(name: str) -> int:
        low = (name or "").lower()
        if low == "tvshow.nfo":
            return 0
        if low == "movie.nfo":
            return 1
        if low == "season.nfo":
            return 2
        if low.endswith(".nfo"):
            return 3
        return 9

    def _nfo_anchor(self, client, mr: MediaRoot,
                    media_type: str = "",
                    entries: Optional[list[FileEntry]] = None,
                    allow_generic: bool = True) -> dict:
        """读取当前目录里的 tvshow.nfo/movie.nfo，提取 ID/标题/年份。

        只读下载小文件；没有 pickcode、没有下载能力或解析失败时返回空。
        同一 Planner 生命周期内按目录缓存，避免重建预览时重复下载。
        """
        entries = list(entries or [])
        entry_key = ",".join(str(e.item.fid) for e in entries)
        key = f"{mr.item.fid}:{media_type}:{entry_key}"
        if key in self._nfo_cache:
            return self._nfo_cache[key]
        files = list(getattr(mr, "nfo_files", []) or [])
        if media_type == "series":
            # season.nfo 里的 <title> 通常是“Season 1”，不能当剧名；
            # 只把 tvshow.nfo 当作剧集锚点，避免污染搜索词。
            files = [f for f in files
                     if (f.name or "").lower() == "tvshow.nfo"]
        elif media_type == "movie":
            files = [f for f in files
                     if (f.name or "").lower() not in ("tvshow.nfo",
                                                       "season.nfo")]
            stems = {os.path.splitext(e.item.name)[0].lower()
                     for e in entries if e.item.name}
            exact = [f for f in files
                     if os.path.splitext(f.name)[0].lower() in stems]
            if exact:
                files = exact
            elif not allow_generic:
                files = []
            else:
                movie_nfo = [f for f in files
                             if (f.name or "").lower() == "movie.nfo"]
                files = movie_nfo or files
        if not files:
            self._nfo_cache[key] = {}
            return {}
        fn = getattr(client, "download_bytes", None)
        if not callable(fn):
            self._nfo_cache[key] = {}
            return {}
        from .nfo import parse_nfo_bytes
        files.sort(key=lambda f: (self._nfo_priority(f.name),
                                  (f.name or "").lower()))
        for item in files[:3]:
            if not item.pickcode:
                continue
            try:
                try:
                    blob = fn(item.pickcode, 2 * 1024 * 1024)
                except TypeError:
                    blob = fn(item.pickcode)
            except Exception as e:
                self.log(f"读取 NFO 失败：{item.name}：{e}")
                continue
            if isinstance(blob, str):
                blob = blob.encode("utf-8", "ignore")
            data = parse_nfo_bytes(blob or b"")
            if not data:
                continue
            # 单集 NFO 的 <showtitle> 才是剧名；tvshow.nfo 没有该字段。
            title = str(data.get("show_title") or data.get("title") or "").strip()
            out = dict(data)
            if title:
                out["title"] = title
            out["nfo_name"] = item.name
            self._nfo_cache[key] = out
            return out
        self._nfo_cache[key] = {}
        return {}

    @staticmethod
    def _apply_nfo_hints(parsed: ParsedName, info: dict) -> None:
        """把 NFO 的标题/年份补进搜索信息，但不覆盖已有的有效片名。"""
        if not info:
            return
        title = str(info.get("title") or "").strip()
        original = str(info.get("original_title") or "").strip()
        if title and (not parsed.title or
                      _is_meaningless_title(parsed.title)):
            parsed.title = title
        queries = list(parsed.queries or [])
        for q in (title, original):
            if q and q not in queries:
                queries.insert(0, q)
        parsed.queries = queries[:8]
        if parsed.year is None and isinstance(info.get("year"), int):
            parsed.year = info["year"]

    def _existing_ids(self, mr: MediaRoot,
                      entries: list[FileEntry] = (),
                      anchor: str = "") -> tuple[str, str]:
        """目录名/上级目录名/文件名里已有的 IMDb/TMDB 标识。

        只认当前目录自己的 ID，以及和片名对得上的上级/文件 ID。
        季目录里混进的另一部剧，即使文件名带 ID，也不能把整季带偏。
        """
        names = [mr.item.name] + list(reversed(list(mr.item.ancestors or [])))
        for idx, n in enumerate(names):
            # 当前选中的目录名是用户明确指定的，始终读取；上级目录要过滤。
            if idx and anchor:
                ap = parse_name(n, is_dir=True)
                if _usable_query(ap.title) and \
                        not titles_agree(ap.title, anchor):
                    continue
            imdb_id, tmdb_id = provider_ids(n)
            if imdb_id or tmdb_id:
                return imdb_id, tmdb_id
        for e in entries:
            if anchor and e.parsed.title and \
                    not titles_agree(e.parsed.title, anchor):
                continue
            imdb_id, tmdb_id = provider_ids(e.item.name)
            if imdb_id or tmdb_id:
                return imdb_id, tmdb_id
        return "", ""

    # ------------------------------------------------------------ 蓝光目录
    def _bdmv_plan(self, mr: MediaRoot) -> PlanItem:
        """BDMV/VIDEO_TS 目录：只改最外层文件夹，不碰内部结构文件。"""
        name = mr.item.name
        parsed = self._context_parsed(mr)
        if name.upper() in ("BDMV", "VIDEO_TS", "CERTIFICATE"):
            p = PlanItem(item=mr.item, media_type="unknown", parsed=parsed)
            p.status = "skip"
            p.note = "这是蓝光结构内部目录，请选择上一级的剧集/电影文件夹。"
            p.selected = False
            return p
        if not parsed.title:
            parsed.title = name
            parsed.queries = [name]

        context_text = " ".join([name] + list(mr.item.ancestors or []))
        movie_hint = bool(re.search(
            r"(?i)\bMOVIE\b|剧场版|映画|(?<![一-鿿])电影(?![一-鿿])",
            context_text))
        series_hint = bool(re.search(
            r"(?i)\b(?:Vol|Disc|BOX|S\d{1,2})\b|"
            r"第\s*[0-9一二三四五六七八九十]+\s*[季期]|全集|完结|OVA|OAD",
            context_text))
        media_type = "movie" if movie_hint and not series_hint else "series"
        path_anime, path_tv, _ = self._path_category_hints(context_text)
        category_hint = ""
        if media_type == "series":
            category_hint = ("tv" if path_tv and not path_anime else
                             "anime" if path_anime and not path_tv else "")
        ex_imdb, ex_tmdb = self._existing_ids(mr)
        match = (self._match_by_ids(parsed, media_type, ex_imdb, ex_tmdb)
                 or self._match(parsed, media_type, category_hint))
        if media_type == "series" and match.confidence < 0.55:
            m2 = (self._match_by_ids(parsed, "movie", ex_imdb, ex_tmdb)
                  or self._match(parsed, "movie"))
            if m2.confidence > match.confidence:
                media_type, match = "movie", m2

        if media_type == "series":
            title = (match.series_title or match.title_zh or
                     match.title_original or
                     strip_season_markers(parsed.title) or parsed.title)
            year = match.series_year or match.year or parsed.year
        else:
            title = (match.title_zh or match.title_original or
                     strip_season_markers(parsed.title) or parsed.title)
            year = match.year or parsed.year
        title = strip_season_markers(_strip_trailing_year(title, year))

        if media_type == "series":
            imdb_id = ex_imdb or match.series_imdb_id
        else:
            imdb_id = ex_imdb or match.imdb_id
        tmdb_id = ex_tmdb or match.tmdb_id
        category = ("movie" if media_type == "movie" else
                    self._detect_category("series", match, parsed,
                                          context_text))

        p = PlanItem(item=mr.item, media_type=media_type, parsed=parsed,
                     match=match, title=title, year=year,
                     confidence=match.confidence, category=category,
                     rename_root=True, series_imdb_id=imdb_id)
        p.context = {"mr": mr, "entries": [], "folder_parsed": parsed,
                     "imdb_id": imdb_id, "tmdb_id": tmdb_id}
        notes = list(match.notes)
        if match.trace:
            notes.append(match.trace)
        notes.append("蓝光 BDMV/VIDEO_TS 目录：只重命名最外层文件夹，"
                     "内部 BDMV/STREAM 等文件保持原样。")
        folder_name = ""
        if media_type == "movie":
            suffix = self._movie_id_suffix(imdb_id, tmdb_id)
            if suffix:
                folder_name = self._insert_id_after_title(name, suffix, True)
                if folder_name:
                    notes.append("电影：IMDb/TMDB 号已放到中文名后，"
                                 "其他规格保持不变。")
        if not folder_name:
            if media_type == "movie" and self._find_title_end(name) >= 0:
                folder_name = name
                notes.append("没有找到 IMDb/TMDB 标识，电影名称保持不变。")
            else:
                folder_name = self._folder_name(p, title, year,
                                                imdb_id, tmdb_id)
        if folder_name and folder_name != name:
            p.ops = [RenameOp(
                fid=mr.item.fid, old_name=name, new_name=folder_name,
                is_dir=True,
                role="show" if media_type == "series" else "movie",
                parent_id=mr.item.parent_id)]
        else:
            notes.append("名称已符合规则，无需修改。")
        # 蓝光目录内部无法可靠判断季/集，统一标为需确认
        p.status = "review" if p.ops else "skip"
        p.selected = False
        p.note = "；".join(dict.fromkeys(notes))
        return p

    def _repair_tmdb(self, match: MatchResult, title: str) -> None:
        """TMDB 标题和 IMDb/豆瓣/Bangumi 明显冲突时，丢弃错误 TMDB。"""
        tmdb = match.tmdb
        if not tmdb:
            return
        # 不要拿 match.title_zh / series_title 当依据：它们本身可能
        # 就是错误 TMDB 条目带进来的（例如“假如是爱”）。
        refs = [title, match.title_original]
        for c in (match.douban, match.bangumi, match.imdb):
            if c:
                refs += [c.title, c.original_title]
        for a in (tmdb.title, tmdb.original_title):
            for b in refs:
                if a and b and strong_titles_agree(a, b):
                    return
        old = match.tmdb_id or tmdb.sid
        match.tmdb = None
        match.tmdb_id = ""
        match.notes.append(f"忽略标题不一致的 TMDB 条目：{old}")
        # 用正确的 IMDb 号反查主剧 TMDB ID（What If -> 91363）
        imdb = match.series_imdb_id or match.imdb_id or (
            match.imdb.sid if match.imdb else "")
        finder = getattr(self.metadata, "tmdb_find_by_imdb", None)
        if imdb and callable(finder):
            try:
                found = finder(imdb, "series")
            except Exception:
                found = None
            if found and found.get("id"):
                match.tmdb_id = str(found["id"])

    def _online_series_title(self, match: MatchResult,
                             year: Optional[int] = None,
                             parsed: Optional[ParsedName] = None) -> str:
        """强制使用联网结果里的主剧名，不拿本地文件名兜底。"""
        # 豆瓣/Bangumi 的中文季条目最可靠；TMDB 可能命中同名的另一部剧。
        values = []
        for c in (match.douban, match.bangumi):
            if c and c.title:
                values.append(c.title)
        values += [match.series_title, match.title_zh]
        if match.imdb and match.imdb.title:
            values.append(match.imdb.title)
        if match.tmdb and match.tmdb.title:
            values.append(match.tmdb.title)
        values.append(match.title_original)
        cleaned: list[str] = []
        for raw in values:
            t = strip_season_and_subtitle(str(raw or "")).strip(
                " ._-–—:：·")
            t = strip_season_markers(t).strip(" ._-–—:：·")
            if not t:
                continue
            # “假如 ? What If” -> “假如 ?”，英文名由 _english_title 单独给
            if re.search(r"[㐀-鿿]", t) and re.search(r"[A-Za-z]", t):
                m = re.match(
                    r"^(.+?[㐀-鿿][^A-Za-z]*?)(?:\s+[A-Za-z].*)?$", t)
                if m:
                    t = m.group(1).strip(" ._-–—:：·")
            if year:
                t = _strip_trailing_year(t, year)
            t = strip_season_markers(t).strip(" ._-–—:：·")
            if t and t not in cleaned:
                cleaned.append(t)
        # 本地目录名就是“葬送的芙莉莲”时，不能被 Bangumi 搜索返回的
        # 同名番外“葬送的芙莉莲 ~●●的魔法~”抢走主剧名。优先选和本地
        # 主标题（去掉季号后）完全一致的候选。
        anchor = norm_title(strip_season_markers(
            (parsed.title if parsed else "") or ""))
        if anchor:
            exact = [t for t in cleaned if norm_title(t) == anchor]
            # 目录是英文名、联网主剧名是中文时，仍优先用中文主剧名
            # （英文名由 _english_title 单独补），不要让英文原名把
            # “降世神通：最后的气宗”挤成 Avatar: The Last Airbender。
            cjk_exact = [t for t in exact if re.search(r"[㐀-鿿]", t)]
            if cjk_exact:
                return cjk_exact[0]
            if exact and not any(re.search(r"[㐀-鿿]", t) for t in cleaned):
                return exact[0]
        return cleaned[0] if cleaned else ""

    # ------------------------------------------------------------ 剧集
    def _tmdb_season_counts(self, plan: PlanItem) -> dict[int, int]:
        """取 TMDB 每季集数；没有 Key/没有结果时返回空字典。"""
        tmdb_id = plan.identity.tmdb_id
        if not tmdb_id:
            return {}
        fn = getattr(self.metadata, "tmdb_tv_structure", None)
        if not callable(fn):
            return {}
        try:
            data = fn(tmdb_id) or {}
        except Exception:
            return {}
        out: dict[int, int] = {}
        for item in data.get("seasons") or []:
            if not isinstance(item, dict):
                continue
            try:
                number = int(item.get("season_number"))
                count = int(item.get("episode_count") or 0)
            except Exception:
                continue
            if count > 0:
                out[number] = count
        return out

    @staticmethod
    def _first_tmdb_season(counts: dict[int, int]) -> tuple[Optional[int], int]:
        positive = sorted((s, c) for s, c in counts.items()
                          if s > 0 and c > 0)
        return positive[0] if positive else (None, 0)

    def _season_remap(self, season: int,
                      local_counts: dict[int, int],
                      tmdb_counts: dict[int, int]
                      ) -> tuple[Optional[int], int]:
        """本地季号 → (TMDB 季号, 集号偏移)。

        用于「本地按官方分季，TMDB 合并成一季」的情况：

            本地 S1(13) + S2(12) + S3(5)
            TMDB 只有 S1(30)

            本地 S2 → (TMDB 1, +13)   取 TMDB S01E14 当 S2E01
            本地 S3 → (TMDB 1, +25)

        返回 (None, 0) 表示不需要换算，按原季号取。
        """
        if not tmdb_counts:
            return None, 0
        if season in tmdb_counts:
            return None, 0            # TMDB 有这个季，正常取
        if season <= 0:
            return None, 0            # 第 0 季（特别篇）不换算
        # 前置季集数之和：优先用本地已知的集数
        offset = 0
        for prev in range(1, season):
            cnt = local_counts.get(prev) or tmdb_counts.get(prev) or 0
            if not cnt:
                return None, 0        # 前置季集数不明，不敢猜
            offset += cnt
        if offset <= 0:
            return None, 0
        # 找到能容纳 offset+1 的 TMDB 季
        n = 1
        acc = 0
        for num in sorted(tmdb_counts):
            if num <= 0:
                continue
            if acc + tmdb_counts[num] >= offset + 1:
                return num, offset - acc
            acc += tmdb_counts[num]
            n = num
        return None, 0

    def _cumulative_offset(self, season: int, eps: list[int],
                           counts: dict[int, int]) -> int:
        """判断某季是否用了累计集号，返回需要减掉的偏移量（0 表示不改）。

        例：第 2 季 TMDB 24 集，文件却是 E25~E48（第 1 季 24 集之后的
        累计编号），此时偏移 24 → E01~E24。

        只有全部条件满足才返回非零，宁可少改也不改错：
          1. 该季有明确集数
          2. 集号全部越界（不是个别文件写错）
          3. 集号数量不超过本季集数
          4. 最小集号减偏移后正好是 1
        """
        count = counts.get(season) or 0
        if not count or not eps:
            return 0
        uniq = sorted(set(eps))
        if len(uniq) < 2:          # 只 1 个文件不足以判断，避免误判
            return 0
        if min(uniq) <= count:     # 还有集号在本季范围内 → 不是纯累计
            return 0
        if len(uniq) > count:      # 比本季集数还多 → 不像单季
            return 0
        # 累计起点 = 前面所有季的集数之和
        prior = sum(c for s2, c in counts.items()
                    if 0 < s2 < season and c > 0)
        if prior and min(uniq) - prior == 1:
            return prior
        # 没有前置季信息时，按「最小集号 - 1」推断
        off = min(uniq) - 1
        return off if off > 0 else 0

    def _tmdb_absolute_hint(self, ep: Optional[int],
                            counts: dict[int, int]) -> bool:
        """没有季标记、但集号超过 TMDB 第一季集数：疑似总集编号。

        只有 TMDB 明确有两季以上时才启用，避免单季番剧被误判。
        """
        if ep is None or not counts:
            return False
        positive = [(s, c) for s, c in counts.items() if s > 0 and c > 0]
        if len(positive) < 2:
            return False
        _, first_count = self._first_tmdb_season(counts)
        return bool(first_count and ep > first_count)

    def season_counts_for_plan(self, plan: PlanItem) -> dict[int, int]:
        """供季集映射界面读取 TMDB 每季集数。"""
        return self._tmdb_season_counts(plan)

    def infer_episode_rows(self, plan: PlanItem,
                           use_overrides: bool = True) -> list[dict]:
        """给出每个视频当前推断的季/集，供人工映射界面显示。"""
        entries = [e for e in (plan.context.get("entries") or [])
                   if e.is_video]
        counts = self._tmdb_season_counts(plan)
        mr: Optional[MediaRoot] = plan.context.get("mr")
        root_name = mr.item.name if mr is not None else ""
        rows: list[dict] = []
        for e in entries:
            forced = (plan.episode_overrides.get(e.item.fid)
                      if use_overrides else None)
            manual = forced is not None
            if forced is not None:
                season, ep = forced
                source = "手动"
            else:
                ep = e.parsed.episode
                if use_overrides and plan.season_override is not None:
                    season = plan.season_override
                    source = "季号覆盖"
                elif e.folder_season is not None:
                    season = e.folder_season
                    source = "目录"
                elif e.parsed.season is not None:
                    season = e.parsed.season
                    source = "文件"
                else:
                    hinted = (season_from_text(plan.match.title_zh) or
                              season_from_text(plan.match.title_original) or
                              season_from_text(root_name))
                    if hinted is not None:
                        season = hinted
                        source = "标题"
                    elif FINAL_RE.search(plan.parsed.title or "") or \
                            FINAL_RE.search(root_name or ""):
                        season = None
                        source = "最终季"
                    elif self._tmdb_absolute_hint(ep, counts):
                        season = None
                        source = "待分季"
                    else:
                        season = 1
                        source = "默认"
            if ep is not None and ep <= 0:
                ep = None
                source = "无效集号"
            elif ep is None and not manual:
                source = "未识别"
            rows.append({
                "fid": e.item.fid,
                "entry": e,
                "name": e.item.name,
                "season": season,
                "episode": ep,
                "episode_end": e.parsed.episode_end,
                "source": source,
                "manual": manual,
            })
        return rows

    def _series_plan(self, client, mr: MediaRoot, entries: list[FileEntry],
                     folder_parsed: ParsedName, rename_root: bool,
                     is_container: bool) -> Optional[PlanItem]:
        parsed = self._search_parsed(mr, entries, folder_parsed,
                                     prefer_file_title=is_container)
        # 目录名没写季号、季号来自文件名时，用它补进搜索季号：
        # 否则同一部剧会退化成“主剧条目”，集数无法按季校验/自动分季。
        if parsed.season is None and parsed.file_season is not None:
            parsed.season = parsed.file_season
        nfo_info = self._nfo_anchor(client, mr, "series", entries)
        self._apply_nfo_hints(parsed, nfo_info)
        if not parsed.title:
            p = PlanItem(item=mr.item, media_type="series", parsed=parsed)
            p.status = "review"
            p.note = "没有识别出剧名，请手动填写。"
            p.selected = False
            self._mark(p, qc.NO_TITLE)
            return p
        # 原目录/文件名里已有的 IMDb/TMDB 号：先用它解析标题和年份
        ex_imdb, ex_tmdb = self._existing_ids(mr, entries, parsed.title)
        nfo_imdb = str(nfo_info.get("imdb_id") or "")
        nfo_tmdb = str(nfo_info.get("tmdb_id") or "")
        nfo_title = str(nfo_info.get("title") or "")
        # NFO 的 ID 比目录名/文件名更可靠，优先用它，并用 NFO 标题校验。
        nfo_match = (self._match_by_ids(
            parsed, "series", nfo_imdb, nfo_tmdb,
            fallback_title=nfo_title)
            if (nfo_imdb or nfo_tmdb) else None)
        if nfo_match and nfo_info.get("nfo_name"):
            nfo_match.notes.append(
                f"使用 NFO（{nfo_info['nfo_name']}）中的标题/ID。")
        ex_imdb = ex_imdb or nfo_imdb
        ex_tmdb = ex_tmdb or nfo_tmdb
        context_text = " ".join([mr.item.name] +
                                list(mr.item.ancestors or []))
        path_anime, path_tv, _ = self._path_category_hints(context_text)
        category_hint = ("tv" if path_tv and not path_anime else
                         "anime" if path_anime and not path_tv else "")
        # 原目录已经写了中文名 + 日文名 + 年份 + ID 时，直接本地组结果，
        # 不再访问 Bangumi/IMDb/TMDB。容器目录（一个目录里多部剧）不走此路径。
        self._current_entries = list(entries)
        local = self._local_names(mr, folder_parsed, parsed, entries)
        has_id = bool(local["imdb"] or local["tmdb"])
        id_match = None
        if nfo_match is not None:
            match = nfo_match
            id_match = nfo_match
        elif (not is_container and local["zh"] and local["jp"] and
                local["year"] and
                (has_id or not self.options.include_imdb_id)):
            match = MatchResult(
                title_zh=local["zh"], title_original=local["jp"],
                year=local["year"], imdb_id=local["imdb"],
                tmdb_id=local["tmdb"], series_title=local["zh"],
                series_original_title=local["jp"],
                series_year=local["year"],
                series_imdb_id=local["imdb"], country="jp",
                confidence=1.0)
            match.notes.append(
                "原目录已包含中文名/日文名"
                + ("、年份和 ID" if has_id else "和年份")
                + "，未联网获取。")
            if local["imdb"]:
                match.imdb = Candidate(
                    source="imdb", title=local["en"] or local["jp"],
                    original_title=local["en"] or local["jp"],
                    year=local["year"], sid=local["imdb"], kind="tv",
                    extra={"aliases": [a for a in (local["en"], local["jp"])
                                       if a]})
            if local["tmdb"]:
                match.tmdb = Candidate(
                    source="tmdb", title=local["zh"],
                    original_title=local["en"] or local["jp"],
                    year=local["year"], sid=local["tmdb"], kind="tv",
                    extra={"aliases": [a for a in (local["en"], local["jp"])
                                       if a]})
            # 本地组结果也要登记来源条目号，供“按来源命名”使用。
            refs: dict[str, dict] = {}
            if local["imdb"]:
                refs["imdb"] = {"id": local["imdb"],
                                "title": local["en"] or local["jp"],
                                "original_title": local["en"] or local["jp"],
                                "year": local["year"]}
            if local["tmdb"]:
                refs["tmdb"] = {"id": local["tmdb"], "title": local["zh"],
                                "original_title": local["en"] or local["jp"],
                                "year": local["year"]}
            match.source_refs = refs
            id_match = match
        else:
            id_match = self._match_by_ids(parsed, "series", ex_imdb, ex_tmdb)
            match = id_match or self._match(parsed, "series", category_hint)
            if (nfo_imdb or nfo_tmdb) and nfo_match is None:
                match.notes.append(
                    "NFO 中的 IMDb/TMDB 编号未能确认，已继续按标题搜索。")
        category = self._detect_category("series", match, parsed, context_text)

        year = (match.series_year or match.year or parsed.year)
        title = self._online_series_title(match, year, parsed=parsed)
        if not title:
            p = PlanItem(item=mr.item, media_type="series", parsed=parsed,
                         match=match)
            p.status = "review"
            p.selected = False
            p.note = ("没有联网获取到剧集标题，已跳过改名；"
                      "请检查网络或使用手动搜索。")
            self._mark(p, qc.NO_ONLINE_TITLE)
            return p
        title = strip_season_markers(_strip_trailing_year(title, year))
        self._repair_tmdb(match, title)
        # 季条目的 imdb_id 可能是“某一季”的条目，海报墙需要的是主剧 ID；
        # 强制优先使用联网匹配到的主剧 ID。只有联网结果没有 ID 时，
        # 才使用通过标题校验的旧 ID，避免残留 ID 把整部剧改错。
        imdb_id = match.series_imdb_id or (
            ex_imdb if id_match else "")
        tmdb_id = match.tmdb_id or (ex_tmdb if id_match else "")
        confidence = match.confidence

        final_rename = rename_root and not is_container
        display_item = mr.item if final_rename else entries[0].item
        p = PlanItem(item=display_item, media_type="series", parsed=parsed,
                     match=match, title=title, year=year,
                     confidence=confidence, category=category,
                     rename_root=final_rename,
                     series_imdb_id=imdb_id)
        p.context = {"mr": mr, "entries": entries,
                     "folder_parsed": folder_parsed,
                     "imdb_id": imdb_id, "tmdb_id": tmdb_id}

        notes: list[str] = list(match.notes)
        if year is None:
            notes.append("缺少首播年份，目录名会省略年份。")
        conflict_note = self._season_conflict_note(
            parsed, match, id_anchored=bool(id_match or nfo_match))
        if conflict_note:
            notes.append(conflict_note)
        if match.trace:
            notes.append(match.trace)
        if conflict_note or \
                match.confidence < self.options.min_auto_confidence:
            p.status = "review"
        else:
            p.status = "auto"
        p.note = "；".join(dict.fromkeys(notes))
        if conflict_note:
            self._mark(p, qc.SEASON_TITLE_CONFLICT)
        if match.confidence < self.options.min_auto_confidence:
            self._mark(p, qc.LOW_CONFIDENCE)

        self.rebuild(p)
        return p

    # ------------------------------------------------------------ 电影
    def _movie_plan(self, client, mr: MediaRoot, entries: list[FileEntry],
                    folder_parsed: ParsedName,
                    rename_root: bool) -> Optional[PlanItem]:
        videos = [e for e in entries if e.is_video]
        if not videos:
            return None
        parsed = self._search_parsed(mr, videos, folder_parsed,
                                     prefer_file_title=not rename_root)
        nfo_info = self._nfo_anchor(client, mr, "movie", videos,
                                    allow_generic=rename_root)
        self._apply_nfo_hints(parsed, nfo_info)
        if not parsed.title:
            p = PlanItem(item=mr.item, media_type="movie", parsed=parsed)
            p.status = "review"
            p.note = "没有识别出电影名，请手动填写。"
            p.selected = False
            self._mark(p, qc.NO_TITLE)
            return p
        # ID 只用于查元数据；后面的 _movie_ops 仍按电影规则生成改名操作
        ex_imdb, ex_tmdb = self._existing_ids(mr, videos, parsed.title)
        nfo_imdb = str(nfo_info.get("imdb_id") or "")
        nfo_tmdb = str(nfo_info.get("tmdb_id") or "")
        nfo_title = str(nfo_info.get("title") or "")
        nfo_match = (self._match_by_ids(
            parsed, "movie", nfo_imdb, nfo_tmdb,
            fallback_title=nfo_title)
            if (nfo_imdb or nfo_tmdb) else None)
        if nfo_match:
            match = nfo_match
            if nfo_info.get("nfo_name"):
                match.notes.append(
                    f"使用 NFO（{nfo_info['nfo_name']}）中的标题/ID。")
            ex_imdb = nfo_imdb or ex_imdb
            ex_tmdb = nfo_tmdb or ex_tmdb
        else:
            match = (self._match_by_ids(parsed, "movie", ex_imdb, ex_tmdb)
                     or self._match(parsed, "movie"))
            if nfo_imdb or nfo_tmdb:
                match.notes.append(
                    "NFO 中的 IMDb/TMDB 编号未能确认，已继续按标题搜索。")
        title = (match.title_zh or match.title_original or
                 strip_season_markers(parsed.title) or parsed.title)
        title = _strip_trailing_year(title, match.year or parsed.year)
        year = match.year or parsed.year
        imdb_id = ex_imdb or match.imdb_id
        tmdb_id = ex_tmdb or match.tmdb_id
        p = PlanItem(item=mr.item if rename_root else videos[0].item,
                     media_type="movie", parsed=parsed,
                     match=match, title=title, year=year,
                     confidence=match.confidence, category="movie",
                     rename_root=rename_root,
                     series_imdb_id=imdb_id)
        p.context = {"mr": mr, "entries": videos,
                     "folder_parsed": folder_parsed,
                     "imdb_id": imdb_id, "tmdb_id": tmdb_id}
        notes = list(match.notes)
        if year is None:
            notes.append("缺少年份，文件名会省略年份。")
        if match.trace:
            notes.append(match.trace)
        p.status = "auto" if match.confidence >= self.options.min_auto_confidence else "review"
        p.note = "；".join(dict.fromkeys(notes))
        if match.confidence < self.options.min_auto_confidence:
            self._mark(p, qc.LOW_CONFIDENCE)
        self.rebuild(p)
        return p

    # ------------------------------------------------------------ 生成重命名操作
    def rebuild(self, plan: PlanItem) -> PlanItem:
        mr: MediaRoot = plan.context.get("mr")
        if not mr:
            return plan
        # 选了“命名来源”时，标题/年份以该来源条目为准（多次重建也幂等）。
        self._apply_naming_source(plan)
        videos = [e for e in plan.context.get("entries", []) if e.is_video]
        sidecars = [e for e in mr.sidecars]
        title = sanitize_name(plan.identity.title or plan.parsed.title, 220)
        year = plan.identity.year
        if plan.media_type == "series":
            plan.ops, extra_notes = \
                self._series_ops(plan, mr, videos, sidecars, title, year)
        else:
            plan.ops, extra_notes = self._movie_ops(plan, mr, videos,
                                                    sidecars, title, year)
        if extra_notes:
            plan.note = "；".join(dict.fromkeys(
                [n for n in (plan.note.split("；") if plan.note else []) if n] +
                extra_notes))
        plan.selected = bool(plan.ops) and plan.status == "auto"
        if not plan.ops and plan.status not in ("error", "skip"):
            plan.status = "skip"
            if "无需修改" not in plan.note:
                plan.note = (plan.note + "；" if plan.note else "") + "文件名已符合规则，无需修改。"
            plan.selected = False
        return plan

    def _bd_tag(self, plan: PlanItem) -> str:
        """“你的风格”统一使用 [BD-REMUX]。

        原目录里的 [BDMV]/[BDISO]/[BDRip] 只是来源说明，不搬到新文件夹
        开头；否则同一个剧集会一会儿 [BD-REMUX]、一会儿 [BDMV]。
        """
        return "[BD-REMUX]"

    def _find_title_end(self, stem: str) -> int:
        """找到电影名里中文/日文标题的结束位置（用于插入 ID）。"""
        for m in re.finditer(r"[\[【（(]([^\]】）)]*)[\]】）)]", stem):
            content = m.group(1).strip()
            if not re.search(r"[㐀-鿿぀-ヿ]", content):
                continue
            if self._looks_like_release_tag(content):
                continue
            if re.fullmatch(r"(?:19|20)\d{2}", content):
                continue
            return m.end()
        for m in re.finditer(r"[㐀-鿿぀-ヿ]+", stem):
            content = m.group(0)
            if self._looks_like_release_tag(content):
                continue
            return m.end()
        return -1

    def _insert_id_after_title(self, name: str, suffix: str,
                               is_dir: bool) -> str:
        """把 IMDb/TMDB 标识插到中文名后面，其他规格保持不变。

        原名称里已有的标识会先删掉（不管在哪个位置），再按你的规则
        放到中文名/带括号的中文名后面。
        """
        suffix = (suffix or "").strip()
        if not suffix:
            return ""
        stem, ext = (name, "") if is_dir else os.path.splitext(name)
        cleaned = RE_PROVIDER_ID.sub(" ", stem)
        cleaned = re.sub(r"\s{2,}", " ", cleaned)
        cleaned = re.sub(r"\.\s*\.", ".", cleaned)
        cleaned = re.sub(r"\.{2,}", ".", cleaned)
        cleaned = cleaned.strip(" ._-")
        pos = self._find_title_end(cleaned)
        if pos < 0:
            return ""
        if cleaned[pos:pos + len(suffix)].casefold() == suffix.casefold():
            new_stem = cleaned
        else:
            new_stem = cleaned[:pos] + suffix + cleaned[pos:]
        return new_stem + ext

    def _movie_id_suffix(self, imdb_id: str, tmdb_id: str) -> str:
        """电影的 ID 后缀：默认优先 IMDb；设置明确选 tmdb 时才用 TMDB。"""
        if not self.options.include_imdb_id:
            return ""
        style = self.options.imdb_id_style
        if self.options.id_provider == "tmdb" and tmdb_id:
            return _provider_suffix("", tmdb_id, style, "tmdb")
        suffix = _provider_suffix(imdb_id, "", style, "imdb")
        if not suffix and tmdb_id:
            suffix = _provider_suffix("", tmdb_id, style, "auto")
        return suffix

    def _local_second_title(self, plan: PlanItem,
                            local: dict) -> str:
        """原目录/文件名里的第二语言名：日文 → 日文汉字 → 英文/罗马音。"""
        if not local:
            return ""
        base = norm_title(plan.title)

        def _core(text: str) -> str:
            """去掉「」《》等装饰与 DIY中字/字幕 这类说明后的核心名。"""
            t = re.sub(r"[「」『』《》〈〉\[\]()（）【】]", "", text or "")
            t = re.sub(r"(?i)DIY|中字|字幕|简繁|双语|内封|外挂", "", t)
            return norm_title(t)

        for key in ("jp", "jp_kanji", "en"):
            c = sanitize_name(local.get(key, ""), 120)
            if not c:
                continue
            nc = norm_title(c)
            if nc == base:
                continue
            # 目录名是「中文名「日文名」DIY中字」这种写法时，核心内容
            # 其实就是主标题本身，不能再当成第二语言名重复一次。
            core = _core(c)
            if core and base and (core in base or base in core):
                continue
            # 顺带去掉「DIY中字」「简繁字幕」这类版本说明
            cleaned = re.sub(
                r"[「」『』《》〈〉]", "", c)
            cleaned = re.sub(
                r"(?i)\s*(?:DIY|中字|字幕|简繁|双语|内封|外挂)"
                r"(?:中字|字幕)?\s*", "", cleaned)
            cleaned = cleaned.strip(" -_·.")
            if cleaned and norm_title(cleaned) != base:
                return cleaned
        return ""

    def _online_japanese_title(self, plan: PlanItem) -> str:
        """联网结果里的日文原名（假名或汉字）。"""
        candidates: list[str] = []
        if plan.title_override and has_kana(plan.title_override):
            candidates.append(plan.title_override)
        if plan.match.bangumi and plan.match.bangumi.original_title:
            candidates.append(plan.match.bangumi.original_title)
        if plan.match.title_original:
            candidates.append(plan.match.title_original)
        for c in candidates:
            c = sanitize_name(c, 120)
            if not c or norm_title(c) == norm_title(plan.title):
                continue
            # 日文假名，或汉字/汉字+拉丁的日文原名
            if has_kana(c) or re.search(r"[㐀-鿿]", c):
                return c
        return ""

    def _online_romaji_title(self, plan: PlanItem) -> str:
        """联网结果里的拉丁标题，优先像罗马音的那一条。"""
        names: list[str] = []

        def add(v):
            v = sanitize_name(v, 120)
            if v and v not in names:
                names.append(v)

        if plan.match.bangumi and isinstance(plan.match.bangumi.extra, dict):
            for a in plan.match.bangumi.extra.get("aliases") or []:
                add(a)
        for cand in (plan.match.imdb, plan.match.tmdb):
            if not cand:
                continue
            for t in (cand.original_title, cand.title):
                if t:
                    add(t)
        if plan.match.title_original:
            add(plan.match.title_original)

        cleaned: list[str] = []
        for c in names:
            if not c or norm_title(c) == norm_title(plan.title):
                continue
            if self._looks_like_release_tag(c):
                continue
            if re.search(r"[A-Za-z]{2,}", c) and not has_kana(c) and \
                    not re.search(r"[㐀-鿿]", c):
                cleaned.append(c)
        for c in cleaned:
            if RE_ROMAJI_HINT.search(c):
                return c
        return cleaned[0] if cleaned else ""

    def _jp_title(self, plan: PlanItem) -> str:
        """取目录第二段名称：本地日/英文 → Bangumi 日文 → IMDb/TMDB 英文。"""
        local = {}
        mr = plan.context.get("mr")
        if mr and not plan.context.get("manual_match"):
            local = self._local_names(
                mr, plan.context.get("folder_parsed"), plan.parsed,
                plan.context.get("entries") or [])
        return (self._local_second_title(plan, local) or
                self._online_japanese_title(plan) or
                self._online_romaji_title(plan))

    def _episode_subtitle(self, e: FileEntry) -> str:
        """从原始文件名里取集号后面的单集副标题。

        命名是「字段 + 字段 + 字段」拼出来的，副标题这一格只接受
        **干净的文字**：规格、语言标记、发布组、方括号块一律不算。
        拿不到干净内容就返回空，让这一格留空，绝不能把脏串带进名字。

        支持的集号写法：
          - 西方：S01E01 / E01 / EP01
          - 中文：第01集 / 第1话
          - 日式：第01話 / 第1話 / 01話
        日式写法后面常直接跟「副标题」，例如
        「かのこん 第01話 「初めてしちゃう？」」。
        """
        raw = e.item.stem
        m = re.search(
            r"(?i)(?:S\d{1,2}E\d{1,4}|E(?:P)?\d{1,4})"
            r"(?:-E?\d{1,4})?(?:v\d+)?[.\s_-]+(.+)$", raw)
        if not m:
            # 中文/日式集号：第01話、第1话、第01集、第1回
            m = re.search(
                r"第\s*\d{1,4}\s*[話话集回幕]"
                r"[\s.．、,，:：_\-]*"
                r"(「.+?」|『.+?』|【.+?】|\[[^\]]*[㐀-鿿぀-ヿ][^\]]*\]"
                r"|.+)$", raw)
        if not m:
            # 纯数字 + 副标题（01 副标题）
            m = re.search(
                r"(?:^|[\s._-])\d{1,4}[\s._-]+"
                r"(「.+?」|『.+?』|.+)$", raw)
        if not m:
            return ""
        rest = m.group(1)
        # 先剥掉方括号/圆括号块，但**只剥纯规格块**（`[1080p]`、
        # `[cht+chs+jpn]`）；括号里是中日文的属于副标题本身
        # （例：真田小ZOO（无情澡堂 / 浅草参拜））必须保留。

        def _drop_spec_bracket(mm):
            inner = mm.group(0)[1:-1]
            if re.search(r"[㐀-鿿぀-ヿ]", inner):
                return mm.group(0)
            return " "

        rest = re.sub(r"[\[(（【][^\])）】]*[\])）】]", _drop_spec_bracket,
                      rest)
        tokens = re.split(r"[.\s_]+", rest)
        out: list[str] = []
        for tok in tokens:
            tok = tok.strip("[](){}")
            if not tok:
                continue
            # SxxExx 后面紧跟的 2024 是发行年份，不是单集副标题。
            # 例如 Parasyte.The.Grey.S01E06.2024.2160p... 不能变成
            # “S01E06.2024 [2160p …]”。
            if re.fullmatch(r"(?:19|20)\d{2}", tok):
                break
            if RE_SPEC_TOKEN.match(tok):
                break
            if re.fullmatch(r"(?i)(?:repack|proper|rerip|dual|multi|v\d+)",
                            tok):
                break
            # 语言标记（cht+chs+jpn / chs / sc / 简体…）不是副标题
            if re.fullmatch(
                    r"(?i)(?:[a-z]{2,3})(?:[+&][a-z]{2,3})+"
                    r"|chs|cht|sc|tc|jpn?|eng?|gb|big5|zh|简|繁|简繁|双语",
                    tok):
                break
            if "-" in tok:
                base, _, suffix = tok.rpartition("-")
                if base and suffix and suffix.isupper() and len(suffix) >= 2:
                    tok = base
            out.append(tok)
            if len(out) >= 24:
                break
        if out and out[-1].isupper() and len(out[-1]) <= 12 and \
                not re.search(r"[㐀-鿿぀-ヿ()[\]{}（）【】]", out[-1]):
            out.pop()
        if out and len(out) <= 2 and all(t.isupper() for t in out):
            return ""
        return self._clean_subtitle_field(" ".join(out).strip(" -._")[:120])

    @staticmethod
    def _clean_subtitle_field(text: str) -> str:
        """副标题字段的最后一道校验：不像副标题就返回空串。

        命名是字段拼接，每个字段都必须自身干净。这里拦掉：
        分辨率/编码/音轨/语言标记/发布组/纯符号，以及过半是杂串的内容。
        """
        t = str(text or "").strip(" -._")
        if not t:
            return ""
        # 残留的纯规格方括号块（含中日文的括号属于副标题，保留）
        def _drop_spec_bracket(mm):
            inner = mm.group(0)[1:-1]
            if re.search(r"[㐀-鿿぀-ヿ]", inner):
                return mm.group(0)
            return " "

        t = re.sub(r"[\[(（【][^\])）】]*[\])）】]", _drop_spec_bracket, t)
        # 常见的规格/语言/发布组词
        t = re.sub(
            r"(?i)\b(?:1080p?|720p?|2160p?|480p?|4k|8k|uhd|fhd|"
            r"bdremux|bluray|blu-ray|bdrip|web-?dl|webrip|remux|hdtv|"
            r"x264|x265|h\.?264|h\.?265|hevc|avc|av1|10bit|8bit|hi10p|"
            r"aac|flac|dts(?:-hd)?|truehd|atmos|ddp?|ac3|eac3|"
            r"cht|chs|jpn?|eng?|gb|big5|dual|multi|repack|proper)\b",
            " ", t)
        t = re.sub(r"(?i)(?:cht|chs|jpn?|eng?)\+", " ", t)
        t = re.sub(r"\b\d{3,4}-\w+\b", " ", t)      # 788-Remux 这类组名
        t = re.sub(r"\s{2,}", " ", t).strip(" -._·,")
        if not t:
            return ""
        # 去掉后几乎没剩下什么（例如 `1080p][BDRemux][cht+chs+jpn]`），
        # 说明原本就不是副标题。
        if len(t) < 2:
            return ""
        # 没有中日文时：至少得像个词。单个英文词也允许（例如
        # “Subtitle”“Pilot”），但不能是纯数字/纯符号。
        has_cjk = bool(re.search(r"[㐀-鿿぀-ヿ]", t))
        if not has_cjk:
            if not re.fullmatch(r"[A-Za-z][A-Za-z' \-!?.]*", t):
                return ""
        return t[:120]

    def _name_segment(self, plan: PlanItem) -> str:
        """“来源名”那一段：按设置里选的来源取。

        - 所选来源**有**名字时一定用它（不会偷偷换成别的来源）；
        - 所选来源**没有**名字（例如只拿到裸 ID、或该源条目缺失）时，
          回退到原有的英文名推断（IMDb/TMDB/本地），保持旧行为；
        - 选“不显示”则整段省略。
        """
        # 注意：不能用 `or "imdb"`。设置被写成空串时要按“不显示”处理，
        # 否则空值会被悄悄当成 imdb，英文名又冒出来。
        raw = getattr(self.options, "name_segment_source", None)
        source = "imdb" if raw is None else str(raw).strip().lower()
        if source in ("", "none", "off", "no"):
            return ""
        # 用户在「命名规则」里双击自定义输入的任意文字：
        # 它不属于任何已知来源，就当作字面量直接使用，
        # 不能被当成未知来源而走回退（否则输入「111」会被替换掉）。
        if source not in ("imdb", "tmdb", "douban", "bangumi", "local"):
            custom = sanitize_name(str(raw).strip(), 120)
            return custom if custom else ""
        if source == "local":
            name = self._english_title(plan)
            # 联网拿不到英文名时，退回文件名/文件夹里能看到的英文名
            return name or self._english_from_local(plan)
        cand = {
            "imdb": plan.match.imdb,
            "tmdb": plan.match.tmdb,
            "douban": plan.match.douban,
            "bangumi": plan.match.bangumi,
        }.get(source)
        # 方案 1：搜索阶段预取到的英文名优先使用（它属于该来源自己）
        if cand is not None and isinstance(cand.extra, dict):
            pre_en = str(cand.extra.get("english_title") or "").strip()
            if pre_en:
                c0 = sanitize_name(pre_en, 120)
                if c0 and norm_title(c0) != norm_title(plan.title) \
                        and not self._looks_like_release_tag(c0) \
                        and not (is_cjk(c0) and not re.search(
                            r"[A-Za-z]{2,}", c0)):
                    return c0
        ref = plan.match.ref(source)
        raw_names: list[str] = []
        if cand is not None:
            raw_names += [cand.original_title, cand.title]
            if isinstance(cand.extra, dict):
                raw_names += list(cand.extra.get("aliases") or [])
        if not raw_names and ref:
            raw_names += [ref.get("original_title"), ref.get("title")]
        # 「来源名」这一段要的是该来源的**原名/外文名**，
        # 不是中文名：文件名结构是「中文主名称 . 来源名 . SxxExx」，
        # 中文主名称已经由 plan.title 固定给出，这里再来一个中文名
        # 会出现「将夜.长夜」这种重复。
        # 因此优先取不含中文的名字（English/日文原名），
        # 只有来源本身没有外文名时才退回中文名。
        def is_cjk(s: str) -> bool:
            return bool(re.search(r"[\u4e00-\u9fff]", s or ""))

        foreign = [str(x) for x in raw_names if x and not is_cjk(str(x))]
        rest = [str(x) for x in raw_names if x]
        for raw in foreign + rest:
            # 剥掉“第二季/Season 2”这类季号后缀：
            # 豆瓣条目常叫「将夜 第二季」，直接当来源名会出现
            # 「将夜.将夜.第二季」两段中文。
            stripped = strip_season_markers(str(raw or ""))
            for candidate in (stripped, str(raw or "")):
                c = sanitize_name(candidate, 120)
                if not c or norm_title(c) == norm_title(plan.title):
                    continue
                if self._looks_like_release_tag(c):
                    continue
                # 来源名那一段不要中文：中文主名称已经在前面，
                # 再来一段中文就成了「将夜.将夜」。
                if is_cjk(c) and not re.search(r"[A-Za-z]{2,}", c):
                    continue
                # 中文剧在 IMDb 上常只有拼音（Wan Chun Dou Xiao She），
                # 而原文件名里写着真正的英文名（Amusing Club of Wanchun）。
                # 这种情况以文件名里的英文为准。
                local_en = self._english_from_local(plan)
                if local_en and _is_pinyin_of(c, plan.title) and \
                        not _is_pinyin_of(local_en, plan.title):
                    return local_en
                return c
        # 该来源没有可用外文名：回退到英文名推断
        fallback = self._english_title(plan)
        if fallback:
            return fallback
        # 连 IMDb/TMDB 都没有时，从原文件名/目录里抽英文名：
        # 「将夜II.Ever.Night.S02E01…」里就有 Ever Night。
        return self._english_from_local(plan)

    def _english_from_local(self, plan: PlanItem) -> str:
        """从原文件名或文件夹名里抽一段英文名（兜底用）。

        用户常见情况：文件名是「将夜II.Ever.Night.S02E01.2160p…」，
        但 IMDb/TMDB 都没匹配到。此时“来源名”那一段应该退回到
        本地可见的 Ever Night，而不是整段消失。
        """
        mr = plan.context.get("mr")
        seeds: list[str] = []
        for e in (plan.context.get("entries") or []):
            if getattr(e, "is_video", False):
                seeds.append(getattr(e.item, "stem", "") or "")
        if mr is not None:
            seeds.append(getattr(mr.item, "name", "") or "")
            seeds.extend(getattr(mr.item, "ancestors", None) or [])
        for text in seeds:
            if not text:
                continue
            # 先去掉方括号内容：「[Group] 将夜 - 01 [1080p]」里的
            # Group/1080p 都是标签，不是片名。
            text = re.sub(r"[\[【(（][^\]】)）]*[\]】)）]", " ", text)
            # 按分隔符切段，挑出连续的“纯英文字母”段拼成名字：
            # 「将夜II.Ever.Night.S02E01.2160p…」→ Ever Night
            parts = re.split(r"[.\s_\-]+", text)
            run: list[str] = []
            best: list[str] = []
            for part in parts + [""]:
                if re.fullmatch(r"[A-Za-z][A-Za-z']*", part or "") and \
                        part.lower() not in _LOCAL_EN_STOPWORDS and \
                        not _looks_like_tag_token(part):
                    run.append(part)
                    continue
                if len(" ".join(run)) > len(" ".join(best)):
                    best = run
                run = []
            name = " ".join(best).strip()
            if len(name) >= 3:
                return sanitize_name(name, 120)
        return ""

    def _english_title(self, plan: PlanItem) -> str:
        """取英文名（用于 中文名.英文名.SxxExx 这种文件命名）。"""
        names: list[str] = []
        for cand in (plan.match.imdb, plan.match.tmdb):
            if not cand:
                continue
            for t in (cand.original_title, cand.title):
                if t:
                    names.append(t)
        if plan.match.title_original:
            names.append(plan.match.title_original)
        mr = plan.context.get("mr")
        # 非日番剧集强制使用联网英文名，避免把发布组/文件名残片
        # （如 If KKYY@CHDBits）当成英文名。日番仍允许本地日/英文名。
        if mr and not plan.context.get("manual_match") and \
                plan.category == "jp_anime":
            local = self._local_names(
                mr, plan.context.get("folder_parsed"), plan.parsed,
                plan.context.get("entries") or [])
            if local.get("en"):
                names.append(local["en"])
        for c in names:
            c = sanitize_name(c, 120)
            if not c or norm_title(c) == norm_title(plan.title):
                continue
            if self._looks_like_release_tag(c):
                continue
            if re.search(r"[A-Za-z]{2,}", c) and not has_kana(c) and \
                    not re.search(r"[㐀-鿿]", c):
                return c
        online = self._online_english_title(plan)
        if online:
            c = sanitize_name(online, 120)
            if c and re.search(r"[A-Za-z]{2,}", c) and not has_kana(c) and \
                    not re.search(r"[㐀-鿿]", c):
                return c
        return ""

    def _online_english_title(self, plan: PlanItem) -> str:
        """中国电视剧/国产动画补充英文名。

        TMDB 中文条目的 name/original_name 常常还是中文（如“庆余年”），
        需要再用英文接口或 IMDb 号取 “Joy of Life”。
        """
        meta = self.metadata
        if not meta:
            return ""
        kind = "tv" if plan.media_type == "series" else "movie"
        get_en = getattr(meta, "tmdb_english_title", None)
        ident = plan.identity
        if callable(get_en) and ident.tmdb_id:
            en = get_en(ident.tmdb_id, kind)
            if en:
                return en
        get_by_imdb = getattr(meta, "tmdb_english_by_imdb", None)
        if callable(get_by_imdb) and ident.imdb_id:
            en = get_by_imdb(ident.imdb_id, plan.media_type)
            if en:
                return en
        return ""

    def _video_title(self, plan: PlanItem) -> str:
        """日番视频文件名的标题：日文原名优先；没有日文时用罗马音/英文名。

        注意这里和文件夹第二段不同：视频名要尽量用日文，所以先看本地
        日文假名，再看联网日文，最后才用本地/联网的罗马音。
        """
        local = {}
        mr = plan.context.get("mr")
        if mr and not plan.context.get("manual_match"):
            local = self._local_names(
                mr, plan.context.get("folder_parsed"), plan.parsed,
                plan.context.get("entries") or [])
        override = (plan.title_override or "").strip()
        if override and has_kana(override):
            return override
        main = plan.display_title or ""
        if has_kana(main):
            return main

        # 1) 原目录里的日文假名
        c = sanitize_name(local.get("jp", ""), 120)
        if c and norm_title(c) != norm_title(plan.title):
            return c
        # 2) 联网结果里的日文原名
        jp = self._online_japanese_title(plan)
        if jp:
            return jp
        # 3) 原目录里的日文汉字别名
        c = sanitize_name(local.get("jp_kanji", ""), 120)
        if c and norm_title(c) != norm_title(plan.title):
            return c
        # 4) 原目录里的英文/罗马音
        c = sanitize_name(local.get("en", ""), 120)
        if c and norm_title(c) != norm_title(plan.title):
            return c
        # 5) 联网结果里的罗马音/英文
        romaji = self._online_romaji_title(plan)
        if romaji:
            return romaji
        return main or plan.title

    def _folder_season_marker(self, plan: PlanItem) -> str:
        """文件夹名是否追加 S01/S02。

        按用户要求：文件夹统一为「剧名 (年份) [ID]」，不再带 Sxx。
        原目录名里即使写着 S01（如「大理寺少卿游 White Cat Legend S01」），
        也一并去掉，保证整部剧名字规范一致。
        """
        return ""

    @staticmethod
    def _existing_folder_version(name: str) -> int:
        m = RE_FOLDER_VERSION.search(name or "")
        if not m:
            return 0
        try:
            return max(0, int(m.group(1)))
        except ValueError:
            return 0

    def _folder_version_tag(self, plan: PlanItem) -> str:
        number = plan.folder_version
        if number <= 1:
            number = self._existing_folder_version(plan.item.name)
        return f"V{number}" if number > 1 else ""

    def _versioned_folder_name(self, name: str, plan: PlanItem) -> str:
        """把 V2/V3 放到 ID 之前；没有 ID 时放在末尾。"""
        tag = self._folder_version_tag(plan)
        if not tag:
            return name
        existing = RE_FOLDER_VERSION.search(name or "")
        if existing:
            name = (name[:existing.start()] + name[existing.end():]).strip()
            name = re.sub(r"\s{2,}", " ", name)
        m = RE_PROVIDER_ID.search(name or "")
        if m:
            before = name[:m.start()].rstrip()
            after = name[m.start():].lstrip()
            return f"{before} {tag} {after}".strip()
        return f"{name} {tag}".strip()

    def _folder_name(self, plan: PlanItem, title: str,
                     year: Optional[int], imdb_id: str,
                     tmdb_id: str = "") -> str:
        style = self.options.jp_folder_style
        is_jp_series = (plan.media_type == "series" and
                        plan.category == "jp_anime")
        season_part = self._folder_season_marker(plan)
        version_tag = self._folder_version_tag(plan)
        if is_jp_series and style in ("bdremux", "bdremux_suffix",
                                      "bdremux_no_year"):
            jp = self._jp_title(plan)
            body = f"{title} {jp}".strip() if jp else title
            body = (body + season_part).strip()
            id_part = ""
            if self.options.include_imdb_id:
                id_part = _provider_suffix(
                    imdb_id, tmdb_id, self.options.imdb_id_style,
                    self.options.id_provider)
            year_part = ""
            if year and style != "bdremux_no_year":
                year_part = f" ({year})"
            tag = self._bd_tag(plan)
            prefix = tag if style in ("bdremux", "bdremux_no_year") else ""
            suffix = year_part
            if version_tag:
                suffix += f" {version_tag}"
            suffix += id_part
            if style == "bdremux_suffix":
                suffix += f" {tag}"
            room = 240 - len(prefix.encode("utf-8")) - \
                len(suffix.encode("utf-8"))
            body = sanitize_name(body, max(20, room))
            return sanitize_name(prefix + body + suffix, 255)

        # 原目录是“中文名 + 英文名”的，保留英文名，三季统一：
        # 假如...? What If...? S01 (2021) [tmdbid-...]
        # 文件夹固定顺序：中文名 英文名 Sxx (年份) [ID]
        # 日番选了“不使用”（style == "none"）时，也按普通剧集规则处理，
        # 包括保留英文名。
        jp_rule_off = style == "none"
        english_part = ""
        if plan.media_type == "series" and (not is_jp_series or jp_rule_off):
            # 文件夹里的英文段跟「命名规则 → 主名称」下拉保持一致：
            # 选「不显示」就不写英文名，选哪个来源就用那个来源的名字。
            # 同样不能用 `or "imdb"`：空值要按「不显示」处理。
            _raw_src = getattr(self.options, "name_segment_source", None)
            name_src = ("imdb" if _raw_src is None
                        else str(_raw_src).strip().lower())
            if name_src in ("", "none", "off", "no"):
                en = ""
            elif name_src in ("imdb", "tmdb", "douban", "bangumi"):
                en = self._name_segment(plan) or ""
            else:
                en = self._english_title(plan)
            # IMDb 对国产剧常只给拼音（Wan Chun Dou Xiao She），
            # 而原文件名里写着真英文名（Amusing Club of Wanchun）。
            # 拼音让位给本地可见的真英文名。
            local_en = self._english_from_local(plan)
            if local_en and en and _is_pinyin_of(en, title) and \
                    not _is_pinyin_of(local_en, title):
                en = local_en
            elif local_en and not en and name_src != "none":
                en = local_en
            # “What If...?”这类风格标题，文件夹里保留 What If 即可；
            # 英文名里的冒号统一换成空格，避免出现“Avatar： The...”
            en = re.sub(r"(?:\.{2,}|…)\s*[?？]\s*$", "", en or "").strip()
            en = re.sub(r"[:：]", " ", en)
            en = re.sub(r"\s+", " ", en).strip()
            # 只有英文名与主标题完全相同才省掉，
            # 部分重合（标题里已经带了同样的英文）时仍按用户选择输出。
            if en and norm_title(en) != norm_title(title):
                english_part = f" {en}"
        base = title + english_part + season_part
        if year:
            base += f" ({year})"
        version_part = f" {version_tag}" if version_tag else ""
        suffix = ""
        if self.options.include_imdb_id:
            suffix = _provider_suffix(imdb_id, tmdb_id,
                                      self.options.imdb_id_style,
                                      self.options.id_provider)
        # 先给版本号 + ID 后缀留出空间，避免长标题把它们截断
        reserved = len(version_part.encode("utf-8")) + \
            len(suffix.encode("utf-8"))
        base = sanitize_name(base, 240 - reserved)
        return sanitize_name(base + version_part + suffix, 255)

    def naming_ref(self, plan: PlanItem) -> tuple[str, str]:
        """命名来源及其条目号：("douban"/"bangumi"/"imdb"/"tmdb", sid)。

        返回 ("", "") 表示按自动匹配结果命名（维持原有行为）。
        来源只取 plan.name_source（“按此来源命名”指定的任务级来源）。
        """
        source = str(getattr(plan, "name_source", "") or "")
        if source in EPISODE_NAME_SOURCES:
            ref = plan.match.ref(source)
            sid = str(ref.get("id") or "") if ref else ""
            if not sid:
                sid = self._fallback_source_id(plan, source)
            if sid:
                return source, sid
        return "", ""

    def subtitle_ref(self, plan: PlanItem, name_source: str = "",
                     name_sid: str = "") -> tuple[str, str]:
        """副标题该用哪个来源：返回 (source, sid)，("", "") 表示不联网补。

        由设置里的「副标题」下拉决定：
          auto / name_source → 跟随“来源名”所用来源
          imdb/tmdb/douban/bangumi → 指定来源
          keyword → 只用原文件名里的标题，不联网
        """
        pref = str(getattr(self.options, "subtitle_source", "auto")
                   or "auto")
        if pref == "keyword":
            return "", ""
        if pref in ("auto", "name_source"):
            if name_source and name_sid:
                return name_source, name_sid
            # 没有指定来源名：返回空，交给调用方走原来的自动流程
            # （TMDB 分集接口），保证默认行为与以前完全一致。
            return "", ""
        if pref in EPISODE_NAME_SOURCES:
            ref = plan.match.ref(pref)
            sid = str((ref or {}).get("id") or "")
            if not sid:
                sid = self._fallback_source_id(plan, pref)
            return (pref, sid) if sid else ("", "")
        return "", ""

    @staticmethod
    def _fallback_source_id(plan: PlanItem, source: str) -> str:
        m = plan.match
        ident = plan.identity
        if source == "douban":
            return str((m.douban.sid if m.douban else "") or m.douban_id or "")
        if source == "bangumi":
            return str((m.bangumi.sid if m.bangumi else "") or m.bangumi_id or "")
        if source == "imdb":
            return str((m.imdb.sid if m.imdb else "") or ident.imdb_id or "")
        if source == "tmdb":
            return str((m.tmdb.sid if m.tmdb else "") or ident.tmdb_id or "")
        return ""

    def _source_episode_titles(self, plan: PlanItem, season: int,
                               source: str, sid: str) -> dict[int, str]:
        """按命名来源取单集标题；来源没有分集数据时返回空（不混用别的来源）。"""
        if not source or not sid:
            return {}
        fn = getattr(self.metadata, "source_episode_titles", None)
        if not callable(fn):
            # 兼容旧测试桩：只有 TMDB 接口时，仅 TMDB 来源可用
            if source == "tmdb":
                fn = getattr(self.metadata, "season_episode_titles", None)
            if not callable(fn):
                return {}
        try:
            data = fn(source, sid, int(season)) or {}
        except Exception as exc:
            self.log(f"{source} 单集标题获取失败（{sid} S{season}）：{exc}")
            return {}
        return {int(k): str(v) for k, v in data.items()
                if str(v or "").strip()}

    def _apply_naming_source(self, plan: PlanItem) -> None:
        """换命名来源时，只换副标题等“来源相关”信息，不换中文主名称。

        文件名结构是「中文主名称 . 来源名 . SxxExx . 副标题」：
        - 中文主名称来自本地任务（plan.title），**必须固定**
        - 来源名/副标题才跟随所选来源

        以前这里会把 plan.title 换成来源自己的标题，导致选了
        「TMDB 英文名」后整段变成 Ever.Night，中文名丢失。
        """
        source, sid = self.naming_ref(plan)
        if not source:
            return
        ref = plan.match.ref(source)
        label = {"douban": "豆瓣", "bangumi": "Bangumi",
                 "imdb": "IMDb", "tmdb": "TMDB"}.get(source, source)
        self._append_note(
            plan, f"命名来源：{label}（条目 {sid}）；"
                  "来源名、单集副标题按该来源，中文主名称保持不变。")

    @staticmethod
    def _special_texts(plan: PlanItem, entry: FileEntry) -> list[str]:
        """用于匹配 TMDB 特别篇标题的本地标题/别名。"""
        show_keys = {
            norm_title(x) for x in (
                plan.identity.title, plan.title, plan.match.title_zh,
                plan.match.title_original, plan.parsed.title)
            if norm_title(x)
        }
        out: list[str] = []
        for value in [entry.parsed.title] + list(entry.parsed.queries or []):
            text = str(value or "").strip()
            if not text or _is_meaningless_title(text):
                continue
            key = norm_title(text)
            if not key or key in show_keys or key in ("oad", "ova", "sp"):
                continue
            if text not in out:
                out.append(text)
        return out

    def _clean_special_subtitle(self, plan: PlanItem, subtitle: str) -> str:
        """去掉特别篇标题里重复的剧名：南家三姐妹 甜品别腹 → 甜品别腹。"""
        text = str(subtitle or "").strip()
        if not text:
            return ""
        for name in (plan.identity.title, plan.title,
                     plan.match.title_zh, plan.match.title_original):
            name = str(name or "").strip()
            if not name:
                continue
            m = re.match(rf"^\s*{re.escape(name)}\s*[:：.\-_ ]*", text,
                         re.I)
            if m and len(m.group(0)) < len(text):
                cleaned = text[m.end():].strip()
                if cleaned:
                    return cleaned
        return text

    def _assign_specials_episodes(self, plan: PlanItem,
                                  videos: list[FileEntry],
                                  notes: list[str]) -> None:
        """把第 0 集和特别篇文件补成 S00E01…

        覆盖三种来源：
        - OAD/SP/特别篇目录里没有集数的文件；
        - 任意目录里明确写了 SxxE00 的文件；
        - 任意目录里带 [Special]/OVA/OAD/特别篇 等标记、但没有集数的文件。

        优先用 TMDB 第 0 季单集标题做模糊匹配；匹配不到的文件才按
        文件名顺序补号，并把任务降为“需确认”。
        """
        if not videos:
            return
        zero: list[FileEntry] = []
        pending: list[FileEntry] = []
        for e in videos:
            name = e.item.stem or ""
            if RE_EXTRA_FILE.search(name):
                continue
            marked = bool(RE_SPECIAL_FILE.search(name))
            if e.parsed.episode == 0:
                zero.append(e)
            elif marked and not RE_EPISODE_MARKER.search(name):
                # [Special]/[OVA] 里的 [1080] 会被解析器误当成第 1080 集，
                # 只要没有真正的 SxxExx/EP/第N集标记，就按特别篇处理。
                pending.append(e)
            elif e.parsed.episode is None and (e.folder_season == 0 or marked):
                pending.append(e)
        if not zero and not pending:
            return

        explicit = {
            int(e.parsed.episode) for e in videos
            if e.folder_season == 0 and e.parsed.episode
            and int(e.parsed.episode) > 0
        }
        for season, ep in (plan.episode_overrides or {}).values():
            if int(season) == 0 and int(ep) > 0:
                explicit.add(int(ep))
        titles: dict[int, str] = {}
        name_source, name_sid = self.naming_ref(plan)
        if name_source:
            # 按所选来源取特别篇列表；该来源没有特别篇数据时留空，
            # 不借用 TMDB 的第 0 季顺序（两边对特别篇的认定常不一致）。
            titles = self._source_episode_titles(
                plan, 0, name_source, name_sid)
        else:
            tmdb_id = plan.identity.tmdb_id
            fetch = getattr(self.metadata, "season_episode_titles", None)
            if tmdb_id and callable(fetch):
                try:
                    raw = fetch(tmdb_id, 0) or {}
                    titles = {int(ep): str(name).strip()
                              for ep, name in raw.items()
                              if str(name).strip() and int(ep) > 0}
                except Exception as exc:
                    self.log(f"TMDB 特别篇标题获取失败：{exc}")

        def apply(e: FileEntry, ep: int) -> None:
            e.folder_season = 0
            e.parsed.season = 0
            e.parsed.episode = ep
            e.parsed.is_episode = True

        used_eps = set(explicit)
        zero_ep = 0
        if zero:
            # “第0话/第0集/Episode 0”是最强的对应关系；没有时用第一个
            # 特别篇。E00 可能是同一集的不同版本，因此统一用同一个集号，
            # 交给后面的多版本检测加 v2。
            zero_ep = next(
                (ep for ep, title in sorted(titles.items())
                 if RE_ZERO_EPISODE_TITLE.search(title)), 0)
            if not zero_ep and titles:
                zero_ep = min(titles)
                notes.append(
                    "SxxE00 没有找到“第0话”标题，暂按第一个特别篇映射，"
                    "请核对。")
                if plan.status == "auto":
                    plan.status = "review"
                self._mark(plan, qc.SPECIAL_ZERO_GUESSED)
            if not zero_ep:
                zero_ep = 1
                notes.append(
                    "SxxE00 没有 TMDB 特别篇信息，暂映射为 S00E01，"
                    "请用“季集映射…”核对。")
                if plan.status == "auto":
                    plan.status = "review"
                self._mark(plan, qc.SPECIAL_ZERO_GUESSED)
            for e in zero:
                e.special_zero = True
                apply(e, zero_ep)
            used_eps.add(zero_ep)
            notes.append(
                f"检测到第 0 集文件 {len(zero)} 个，已映射为 "
                f"S00E{zero_ep:02d}。")

        texts = {e.item.fid: self._special_texts(plan, e) for e in pending}
        pairs: list[tuple[float, FileEntry, int]] = []
        for e in pending:
            for ep, title in titles.items():
                nt = norm_title(title)
                if not nt:
                    continue
                score = max((fuzz.WRatio(norm_title(q), nt) / 100.0
                             for q in texts.get(e.item.fid, [])),
                            default=0.0)
                if score >= 0.74:
                    pairs.append((score, e, ep))
        pairs.sort(key=lambda x: (-x[0], _natural_key(x[1].item.name), x[2]))
        matched_fids: set[str] = set()
        for _score, e, ep in pairs:
            if e.item.fid in matched_fids or ep in used_eps:
                continue
            apply(e, ep)
            used_eps.add(ep)
            matched_fids.add(e.item.fid)
        rest = [e for e in pending if e.item.fid not in matched_fids]
        rest.sort(key=lambda e: _natural_key(e.item.name))
        forced_ep = 0
        unused_online = sorted(set(titles) - used_eps)
        if len(rest) == 1 and len(unused_online) == 1:
            # 只剩一个文件、TMDB 也只剩一个未用集号：编号是唯一的，
            # 不需要因为“标题没匹配上”把整个任务降为需确认。
            forced_ep = unused_online[0]
            e = rest.pop(0)
            apply(e, forced_ep)
            used_eps.add(forced_ep)
        next_ep = 1
        for e in rest:
            while next_ep in used_eps:
                next_ep += 1
            apply(e, next_ep)
            used_eps.add(next_ep)
            next_ep += 1
        if matched_fids:
            notes.append(
                f"特别篇文件：已按 TMDB 特别篇标题匹配 "
                f"{len(matched_fids)} 个文件为 S00Exx。")
        if forced_ep:
            notes.append(
                f"特别篇有 1 个文件未匹配到标题，已补入唯一剩余的 "
                f"S00E{forced_ep:02d}。")
        if rest:
            notes.append(
                f"特别篇有 {len(rest)} 个文件没有匹配到标题，"
                "已按文件名顺序补为 S00Exx，请用“季集映射…”核对。")
            if plan.status == "auto":
                plan.status = "review"
            self._mark(plan, qc.SPECIAL_UNMATCHED)

    def _series_ops(self, plan: PlanItem, mr: MediaRoot,
                    videos: list[FileEntry], sidecars: list[FileEntry],
                    title: str, year: Optional[int]):
        ops: list[RenameOp] = []
        notes: list[str] = []
        category = plan.category if plan.category != "auto" else \
            self._detect_category(
                "series", plan.match, plan.parsed,
                " ".join([mr.item.name] + list(mr.item.ancestors or [])))
        plan.category = category
        # 以前规格是否写入由分类决定；现在改成显式开关（默认开），
        # 日番本来就从简，保持不写。
        want_specs = category in SPEC_CATEGORIES and bool(
            getattr(self.options, "include_specs", True))
        # 日番视频名用日文；没有日文时用罗马音/英文名，最后才中文。
        # 日番选了“不使用”时，文件名也按普通规则（用中文标题）。
        jp_rule_off = str(getattr(self.options, "jp_folder_style", "")) == "none"
        video_title = title
        if category == "jp_anime" and not jp_rule_off:
            video_title = sanitize_name(
                self._video_title(plan) or title, 220)

        # TMDB 季集结构：用于发现“总集编号”和季集数不一致。
        season_counts = self._tmdb_season_counts(plan)
        first_season_num, first_season_count = \
            self._first_tmdb_season(season_counts)
        absolute_hint = False
        unknown_season = False

        # OAD/SP/特别篇目录通常没有 SxxExx；先补成 S00E01…
        self._assign_specials_episodes(plan, videos, notes)

        # 解析每一集的季/集
        resolved: list[tuple[FileEntry, Optional[int], Optional[int], Optional[int], bool]] = []
        for e in videos:
            forced = plan.episode_overrides.get(e.item.fid)
            if forced is not None:
                season, ep = forced
                confirmed = True
            else:
                folder_season = e.folder_season
                file_season = e.parsed.season
                if plan.season_override is not None:
                    season = plan.season_override
                    confirmed = True
                elif folder_season is not None:
                    season = folder_season
                    confirmed = True
                    if file_season is not None and \
                            file_season != folder_season:
                        notes.append(f"{e.item.name} 的季号和目录不一致（目录 S{folder_season:02d}，文件 S{file_season:02d}），按目录处理。")
                elif file_season is not None:
                    season = file_season
                    confirmed = True
                else:
                    hinted = (season_from_text(plan.match.title_zh) or
                              season_from_text(plan.match.title_original) or
                              season_from_text(mr.item.name))
                    if hinted is not None:
                        season = hinted
                        confirmed = True
                    elif FINAL_RE.search(plan.parsed.title or "") or \
                            FINAL_RE.search(mr.item.name or ""):
                        season = None
                        confirmed = False
                        unknown_season = True
                    elif self._tmdb_absolute_hint(e.parsed.episode,
                                                  season_counts):
                        # 文件只有 E13、E14…，TMDB S01 只有 12 集：
                        # 不能直接写成 S01E13，先暂停集数改名。
                        season = None
                        confirmed = False
                        absolute_hint = True
                    else:
                        season = 1
                        confirmed = True
            # 集号统一在这里取：以前只在 else 分支里赋值，
            # 走 elif（如根目录的 SxxExx 文件）时 ep 是残留值。
            ep = e.parsed.episode
            if ep is not None and ep <= 0:
                notes.append(f"{e.item.name} 的集号是 0，可能是菜单/花絮，已跳过。")
                ep = None
            elif ep is None:
                notes.append(f"{e.item.name} 没有识别到集数，已跳过。")
            if season is None:
                plan.season_confirmed = False
            resolved.append((e, season, ep, e.parsed.episode_end, confirmed))
        plan.episodes = sorted({ep for _, _, ep, _, _ in resolved if ep is not None})
        plan.seasons = sorted({s for _, s, _, _, _ in resolved if s is not None})
        plan.specs = ""

        if unknown_season:
            notes.append("标题含“最终季/Part”等信息，无法自动确定季号，请手动选择季。")
        if absolute_hint:
            notes.append(
                f"文件没有季标记，但集号超过 TMDB 第 {first_season_num} 季的 "
                f"{first_season_count} 集；可能是总集编号，已暂停集数改名，"
                "请手动选择季。")

        # 明确写了 Sxx 时做集数校验；能确定是「累计集号」时自动纠正。
        if season_counts:
            by_season: dict[int, list[int]] = {}
            for _, season, ep, _, _ in resolved:
                if season is not None and ep is not None:
                    by_season.setdefault(season, []).append(ep)
            # 逐季判断是否需要「累计集号 → 本季集号」的偏移纠正
            offsets: dict[int, int] = {}
            for season, eps in sorted(by_season.items()):
                count = season_counts.get(season)
                if not count:
                    continue
                uniq = sorted(set(eps))
                if max(uniq) <= count:
                    continue        # 本季范围内，不用改
                off = self._cumulative_offset(season, uniq, season_counts)
                if off:
                    offsets[season] = off
                    notes.append(
                        f"第 {season} 季的集号是累计编号（E{uniq[0]:02d}~"
                        f"E{uniq[-1]:02d}），已按 TMDB 本季 {count} 集"
                        f"自动换算为 E{uniq[0] - off:02d}~"
                        f"E{uniq[-1] - off:02d}。")
                else:
                    notes.append(
                        f"TMDB 第 {season} 季共 {count} 集，本任务出现 "
                        f"E{max(uniq):02d}；请核对是否混入其他季或使用总集编号。")
            if offsets:
                # 就地改写 resolved 里的集号，后续所有改名都用换算后的值
                resolved = [
                    (e, season, (ep - offsets[season])
                     if (season in offsets and ep is not None) else ep,
                     ep_end, confirmed)
                    for e, season, ep, ep_end, confirmed in resolved]
                plan.episodes = sorted(
                    {ep for _, _, ep, _, _ in resolved if ep is not None})

        # 电视剧/国产动画/美漫/欧美动画：中文名.来源名.SxxExx.副标题 [规格]
        english_title = ""
        online_subs: dict[tuple[int, int], str] = {}
        name_source, name_sid = self.naming_ref(plan)
        if category in DOTTED_CATEGORIES or category == "jp_anime":
            # “来源名”那一段：按设置里选的来源取（none 表示不显示）
            english_title = self._name_segment(plan)
            # 只有「来源名与主标题完全一样」时才省掉这一段，
            # 避免 Ever.Night.2.Ever.Night 这种纯重复。
            #
            # 注意：不能用“包含/大致相同”来判。主标题本身带英文
            # （如「Thunderbolt Fantasy 东离剑游记」）时，英文段
            # 「Thunderbolt Fantasy」确实包含在标题里，但它仍是用户
            # 明确选的「英文名段」，必须照常输出。
            if english_title and title and \
                    norm_title(english_title) == norm_title(title):
                english_title = ""
            seasons = sorted({s for _, s, ep, _, _ in resolved
                              if s is not None and ep is not None})
            # 本地每季实际有多少集：用于「TMDB 合并成一季」时的集号换算
            local_season_counts: dict[int, int] = {}
            for _, _s, _ep, _, _ in resolved:
                if _s is None or _ep is None:
                    continue
                local_season_counts[_s] = local_season_counts.get(_s, 0) + 1
            source_empty = False
            # 副标题用哪个来源：由设置里的「副标题」下拉决定
            sub_source, sub_sid = self.subtitle_ref(
                plan, name_source, name_sid)
            for s in seasons:
                ep_offset = 0
                # 是否联网只由「副标题」设置决定，**不能**因为文件名里
                # 已经有副标题就跳过——那样选了 TMDB/豆瓣 也永远拿不到
                # 站点的分集名（曾在日式集号能正常提取后暴露）。
                if str(getattr(self.options, "subtitle_source", "auto")
                       or "auto") == "keyword":
                    # 只用文件名里的标题，不联网补
                    continue
                if sub_source:
                    # 按所选来源取单集标题；该来源没有分集数据时留空，
                    # 绝不悄悄混入其他来源（尤其是 TMDB）的标题。
                    data = self._source_episode_titles(
                        plan, s, sub_source, sub_sid)
                    if not data:
                        source_empty = True
                else:
                    tmdb_id = plan.identity.tmdb_id
                    fetch_titles = getattr(self.metadata,
                                           "season_episode_titles", None)
                    # 每季都必须重新取：不能沿用上一季的 data，
                    # 否则 S2 会把 S1 的标题再写一遍（键错位）。
                    data = {}
                    if tmdb_id and fetch_titles:
                        # 本地按官方分季、TMDB 合成一季时：
                        # 把本地季号换算到 TMDB 的季，集号加上前置季偏移。
                        # 例：本地 S2E01 → TMDB S01E14（S1 共 13 集）。
                        remap_season, ep_offset = self._season_remap(
                            s, local_season_counts, season_counts)
                        fetch_season = (s if remap_season is None
                                        else remap_season)
                        try:
                            data = fetch_titles(tmdb_id, fetch_season) or {}
                        except Exception as exc:
                            self.log(f"单集副标题获取失败：{exc}")
                            data = {}
                    if data and ep_offset:
                        notes.append(
                            f"本地第 {s} 季在网站上没有独立条目，"
                            f"已按累计集号取用第 {fetch_season} 季的"
                            f"第 {ep_offset + 1} 集起的副标题"
                            f"（文件名仍写作 S{s:02d}Exx）。")
                if ep_offset:
                    # 本地 S2E01 ←→ TMDB S1 第 14 集：偏移加在本地集号上
                    for ep_num, ep_title in (data or {}).items():
                        local_ep = ep_num - ep_offset
                        if local_ep >= 1:
                            online_subs[(s, local_ep)] = ep_title
                else:
                    for ep_num, ep_title in (data or {}).items():
                        online_subs[(s, ep_num)] = ep_title
            if source_empty:
                label = NAMING_SOURCE_LABELS.get(name_source, name_source)
                self._mark(plan, qc.name_source_no_episodes(label))

        # 季目录重命名（纯字幕目录 ass/sup/subs 等不参与，不当季目录处理）
        # 只在「本次分析的目录就是这部作品的主目录」时才改季目录。
        # 分析某个季子目录（如「进击的巨人 S4[...最终季]」「Specials」）时，
        # mr.season_dirs 仍会带上同级的其他季，无差别改名会改到别人的目录。
        _self_in_seasons = any(
            sd.fid == mr.item.fid for sd in mr.season_dirs)
        _self_is_season = is_season_dir(mr.item.name) or \
            is_part_dir(mr.item.name) or is_specials_dir(mr.item.name)
        _may_rename_seasons = not (
            _self_in_seasons or _self_is_season or mr.root_season is not None)
        if not _may_rename_seasons and mr.season_dirs:
            notes.append(
                "当前分析的是某一季/分部目录，已跳过季目录改名"
                "（避免改动同级的其他季）。")

        if self.options.rename_season_folders and mr.season_dirs and \
                _may_rename_seasons:
            seen: dict[int, int] = {}
            for sd in mr.season_dirs:
                if is_subs_dir(sd.name):
                    continue
                s = season_from_dir(sd.name)
                if s is None:
                    continue
                seen[s] = seen.get(s, 0) + 1
            # 按季号排序输出：磁盘顺序在 Windows 下是字母序，
            # 「第五季」会排在「第四季」后面，看起来像跳号。
            _sorted_season_dirs = sorted(
                (d for d in mr.season_dirs if not is_subs_dir(d.name)),
                key=lambda d: (season_from_dir(d.name) is None,
                               season_from_dir(d.name) or 0,
                               d.name))
            for sd in _sorted_season_dirs:
                s = season_from_dir(sd.name)
                if s is None:
                    continue
                if seen.get(s, 0) > 1:
                    notes.append(f"多个目录都对应第 {s} 季，已跳过季目录改名。")
                    continue
                target = "Specials" if s == 0 else f"Season {s:02d}"
                if sd.name == target:
                    continue
                ops.append(RenameOp(fid=sd.fid, old_name=sd.name,
                                    new_name=target, is_dir=True,
                                    role="season", parent_id=sd.parent_id))

        # 同一季同一集多文件：区分合理多版本与疑似重复/错集
        analysis = analyze_episode_versions(
            [(e, s, ep) for e, s, ep, _, _ in resolved])
        plan.version_groups = analysis.groups
        multi_groups = analysis.multi_versions
        duplicate_groups = analysis.duplicates
        # 先清掉上一轮生成的版本/重复提示，避免用户修正映射后仍显示旧提示。
        if plan.version_notes:
            stale = set(plan.version_notes)
            plan.note = "；".join(
                x for x in (plan.note.split("；") if plan.note else [])
                if x and x not in stale)
            plan.version_notes = []
        version_notes: list[str] = []
        if multi_groups:
            version_notes.extend(g.note for g in multi_groups[:2])
            if len(multi_groups) > 2:
                version_notes.append(
                    f"另有 {len(multi_groups) - 2} 组同集多版本，"
                    "已在文件名中用 v2/v3 区分。")
        if duplicate_groups:
            version_notes.extend(g.note for g in duplicate_groups[:2])
            if len(duplicate_groups) > 2:
                version_notes.append(
                    f"另有 {len(duplicate_groups) - 2} 组疑似重复，"
                    "请在预览中核对。")
            version_notes.append("疑似重复/错集不会自动勾选，请核对后再改名。")
            if plan.status == "auto":
                plan.status = "review"
            self._mark(plan, qc.DUPLICATE_EPISODES)
            plan.duplicate_review = True
        elif plan.duplicate_review:
            # 用户通过季集映射修正后，恢复原来自动状态。
            if plan.status == "review" and \
                    plan.confidence >= self.options.min_auto_confidence:
                plan.status = "auto"
            plan.duplicate_review = False
        plan.version_notes = version_notes
        notes.extend(version_notes)

        video_map: list[tuple[FileEntry, str, str]] = []  # (entry, old_stem, new_stem)
        for e, season, ep, ep_end, confirmed in resolved:
            if season is None or ep is None:
                continue
            specs = quality_suffix(e.parsed) if want_specs else ""
            if specs and not plan.specs:
                plan.specs = specs
            ext = e.item.ext_raw
            subtitle = ""
            if category in DOTTED_CATEGORIES or category == "jp_anime":
                # 网站（TMDb/所选来源）的分集名优先；只有网站没有时才
                # 退回原文件名里的副标题。原文件名常混着罗马音、日文
                # 原名和发布组信息（例：S00E16 關於「沙漠的パスタ大作戦」
                # Youjo Senki - Sabaku no Pasta…），不如站点标题规范。
                # 例外：副标题设置成「只取原文件名里的标题」时不联网。
                only_keyword = str(
                    getattr(self.options, "subtitle_source", "auto")
                    or "auto") == "keyword"
                if only_keyword:
                    subtitle = self._episode_subtitle(e)
                else:
                    subtitle = (online_subs.get((season, ep), "") or
                                self._episode_subtitle(e))
                if season == 0 and subtitle:
                    subtitle = self._clean_special_subtitle(plan, subtitle)
            version_no = analysis.version_numbers.get(e.item.fid, 0)
            version = f"v{version_no}" if version_no > 1 else ""
            if category in DOTTED_CATEGORIES:
                new_name = naming_rule.build_episode_filename(
                    title, season, ep, ext=ext,
                    name_segment=english_title, subtitle=subtitle,
                    specs=specs, ep_end=ep_end, version=version)
            elif category == "jp_anime" and \
                    str(getattr(self.options, "jp_folder_style", "")) != "none":
                # 日番保留简洁命名；同集多文件时仍加 v2，避免同名冲突。
                new_name = _episode_name(video_title, season, ep, ep_end,
                                         ext, specs, subtitle, version)
            else:
                # 日番选了「不使用」时按普通规则命名：
                # 来源名、副标题、规格都跟其它剧集一样由「命名规则」决定，
                # 而不是继续用日番的简洁格式把英文名丢掉。
                new_name = naming_rule.build_episode_filename(
                    title, season, ep, ext=ext,
                    name_segment=english_title, subtitle=subtitle,
                    specs=specs, ep_end=ep_end, version=version)
            old_stem = e.item.stem
            new_stem = new_name[:-len(ext)] if ext else new_name
            video_map.append((e, old_stem, new_stem))
            if e.item.name != new_name:
                ops.append(RenameOp(fid=e.item.fid, old_name=e.item.name,
                                    new_name=new_name, is_dir=False,
                                    role="episode", parent_id=e.item.parent_id))

        # 字幕/音轨（多字幕机制：每轮重建都重新归集）
        # 核心规则：本软件改的是**视频文件名**，视频改了才顺道改字幕。
        # 如果这一轮没有任何视频获得新名字（例如没匹配到条目、
        # 集号无法确定），字幕/音轨一律保持原名，不做任何改动。
        self._pending_multi_subs = []
        # 只有「视频这一轮确实改了名」才处理字幕：video_map 非空但名字
        # 没变化的情况不算（例如没匹配到条目时算出的名字与原名相同）。
        video_renamed = any(
            op.role == "episode" for op in ops)
        if self.options.rename_subtitles and sidecars and video_renamed:
            sub_ops, sub_notes = self._sidecar_ops(sidecars, video_map)
            ops += sub_ops
            notes += sub_notes
            # 把「待确认的多份字幕」挂到任务上，界面据此提示用户
            if self._pending_multi_subs:
                plan.multi_subs = list(self._pending_multi_subs)
                modes = {d["mode"] for d in self._pending_multi_subs}
                if len(modes) == 1:
                    plan.multi_sub_mode = modes.pop()
                else:
                    # 各集模式不同时，优先报告信息量最大的那个
                    # （triple > jp_bilingual / zh_bilingual > other）
                    if "triple" in modes:
                        plan.multi_sub_mode = "triple"
                    elif "jp_bilingual" in modes or \
                            "zh_bilingual" in modes:
                        plan.multi_sub_mode = (
                            "jp_bilingual" if "jp_bilingual" in modes
                            else "zh_bilingual")
                    else:
                        plan.multi_sub_mode = "other"
                eps = sorted({d["episode"] for d in
                              self._pending_multi_subs
                              if d["episode"][1] is not None})
                label = self._MULTI_SUB_MODES.get(
                    plan.multi_sub_mode, "多份字幕")
                notes.append(
                    f"检测到多字幕：{len(self._pending_multi_subs)} 份字幕"
                    f"涉及第 {', '.join(str(e[1]) for e in eps)} 集"
                    f"（{label}）。为避免误改，这些字幕暂未重命名，"
                    "可在预览窗口确认后再处理。")
            else:
                plan.multi_subs = []
                plan.multi_sub_mode = ""

        # 剧集文件夹
        _self_season = (season_from_dir(mr.item.name)
                        if mr.item.is_dir else None)
        # 父目录是否已经是同一部作品。是的话，本目录是它的季子目录，
        # 只能改成 Season NN；否则本目录是作品根目录，要改成剧集文件夹名。
        _parent_is_same_show = False
        try:
            _anc = list(mr.item.ancestors or [])
            if _anc and title:
                _pq = parse_name(_anc[-1], is_dir=True).title
                _parent_is_same_show = bool(
                    _pq and titles_agree(_pq, title))
        except Exception:      # noqa: BLE001
            _parent_is_same_show = False
        _self_is_plain_season = (
            mr.item.is_dir and _self_season is not None and
            (_is_pure_season_dir(mr.item.name) or
             is_specials_dir(mr.item.name) or
             # 带作品名的季子目录：父目录就是这部作品时才当季目录
             (_parent_is_same_show and
              (looks_like_season_dir(mr.item.name) or
               is_season_dir(mr.item.name)))))
        # 只有当前分析对象是**目录**时才改文件夹名。
        # 用户直接选中视频文件时，analyze() 会把文件包成一个 MediaRoot，
        # 但 mr.item 仍是文件本身——不加这道判断就会给视频文件生成
        # 一条 is_dir=True 的改名操作，和视频自己那条撞车。
        if plan.rename_root and not plan.context.get("is_container") and \
                mr.item.is_dir and not _self_is_plain_season:
            ident = plan.identity
            folder_name = self._folder_name(
                plan, title, year, ident.imdb_id, ident.tmdb_id)
            if mr.item.name != folder_name:
                ops.insert(0, RenameOp(fid=mr.item.fid, old_name=mr.item.name,
                                       new_name=folder_name, is_dir=True,
                                       role="show", parent_id=mr.item.parent_id))
        elif _self_is_plain_season and self.options.rename_season_folders:
            # 选中的本身就是某一季的目录（Season 04 / Specials / S4...）：
            # 按季节改名为 Season NN / Specials，不能改成剧集文件夹名
            # ——那会和父目录撞名。
            target = "Specials" if _self_season == 0 else \
                f"Season {_self_season:02d}"
            if mr.item.name != target:
                ops.insert(0, RenameOp(fid=mr.item.fid,
                                       old_name=mr.item.name,
                                       new_name=target, is_dir=True,
                                       role="season",
                                       parent_id=mr.item.parent_id))
        elif mr.item.is_dir and is_specials_dir(mr.item.name) and \
                self.options.rename_season_folders:
            # 选中的本身就是「特别篇」容器目录：它是第 0 季，
            # 不能改成剧集文件夹名（会和父目录同名、把两季并成一季），
            # 按 Emby/Jellyfin 惯例改成 Specials。
            if mr.item.name != "Specials":
                ops.insert(0, RenameOp(fid=mr.item.fid, old_name=mr.item.name,
                                       new_name="Specials", is_dir=True,
                                       role="season",
                                       parent_id=mr.item.parent_id))

        if not plan.season_confirmed:
            # 季号没确认前，不生成集数改名，避免改错
            ops = [o for o in ops if o.role in ("show", "season")]
            plan.selected = False
            plan.status = "review"
            self._mark(plan, qc.SEASON_UNCONFIRMED)
        return ops, notes

    def _movie_ops(self, plan: PlanItem, mr: MediaRoot,
                   videos: list[FileEntry], sidecars: list[FileEntry],
                   title: str, year: Optional[int]):
        ops: list[RenameOp] = []
        notes: list[str] = []
        counts = Counter()
        for e in videos:
            counts[e.item.stem.lower()] += 1
        # 电影：优先把 IMDb 号插到中文名后面；只有 TMDB 号时才用 TMDB。
        # 写法仍按设置里的“标识写法”，但不会因为 auto 把 IMDb 换成 TMDB。
        ident = plan.identity
        id_suffix = self._movie_id_suffix(ident.imdb_id, ident.tmdb_id)
        # 没有电影文件夹时（散落在“电影”目录里），把 ID 写进文件名
        loose_id = "" if plan.rename_root else id_suffix
        used_insert = False
        kept_original = False
        targets: dict[str, int] = {}
        video_map: list[tuple[FileEntry, str, str]] = []
        for e in videos:
            disamb = ""
            spec = self._quality_tag(e.parsed)
            if len(videos) > 1:
                disamb = spec or ""
            ext = e.item.ext_raw
            moved = self._insert_id_after_title(
                e.item.name, id_suffix, False) if id_suffix else ""
            if moved:
                new_name = moved
                used_insert = True
            elif self._find_title_end(os.path.splitext(e.item.name)[0]) >= 0:
                # 有中文标题但没有 ID：保留原名和规格
                new_name = e.item.name
                kept_original = True
            else:
                new_name = _movie_name(title, year, ext, disamb, loose_id)
            # 目标重名：再用分辨率/序号区分
            if new_name.lower() in targets:
                targets[new_name.lower()] += 1
                base, tail_ext = os.path.splitext(new_name)
                new_name = f"{base}.v{targets[new_name.lower()] + 1}{tail_ext}"
                notes.append(f"多个版本重名，已用版本号区分：{e.item.name}")
            else:
                targets[new_name.lower()] = 1
            new_stem = new_name[:-len(ext)] if ext else new_name
            video_map.append((e, e.item.stem, new_stem))
            if e.item.name != new_name:
                ops.append(RenameOp(fid=e.item.fid, old_name=e.item.name,
                                    new_name=new_name, is_dir=False,
                                    role="movie", parent_id=e.item.parent_id))

        if self.options.rename_subtitles and sidecars:
            sub_ops, sub_notes = self._sidecar_ops(sidecars, video_map)
            ops += sub_ops
            notes += sub_notes

        if plan.rename_root and mr.item.is_dir:
            folder_name = ""
            if id_suffix:
                folder_name = self._insert_id_after_title(
                    mr.item.name, id_suffix, True)
            if folder_name:
                folder_name = self._versioned_folder_name(folder_name, plan)
                used_insert = True
            elif self._find_title_end(mr.item.name) >= 0:
                # 中文电影文件夹但找不到 ID：文件夹保持原名
                folder_name = self._versioned_folder_name(
                    mr.item.name, plan)
                kept_original = True
            else:
                folder_name = self._folder_name(
                    plan, title, year, ident.imdb_id, ident.tmdb_id)
            if mr.item.name != folder_name:
                ops.insert(0, RenameOp(fid=mr.item.fid, old_name=mr.item.name,
                                       new_name=folder_name, is_dir=True,
                                       role="movie", parent_id=mr.item.parent_id))
        if used_insert:
            notes.append("电影：IMDb/TMDB 号已放到中文名后，其他规格保持不变。")
        elif kept_original:
            notes.append("没有找到 IMDb/TMDB 标识，电影名称保持不变。")
        return ops, notes

    def _quality_tag(self, parsed: ParsedName) -> str:
        q = quality_suffix(parsed)
        if q:
            return q.split()[0]
        m = RE_RESOLUTION.search(parsed.raw or "")
        return m.group(1) if m else ""

    # ------------------------------------------------------------ 字幕匹配
    # 字幕语言标记：必须保留在文件名末尾，否则「简日 JPSC」和
    # 「繁日 JPTC」会被改成同一个名字而互相覆盖。
    # 先匹配「限定词 + 日军标记」的完整组合（CN-ja / TW-ja / SC-JP …），
    # 否则会只取到尾巴上的 ja，让简体日字与繁体日字重名。
    # 语言标记之间的连接符：- _ & + . （chs&jpn / jpsc+chs / zh.cn.ja）
    _LANG_SEP = r"[-_&+.]"
    _LANG_TAG_RE = re.compile(
        r"(?i)[.\-_&+]("
        r"(?:cn|tw|sc|tc|chs|cht|gb|big5|zh" + _LANG_SEP + r"?(?:cn|tw|hans|hant))"
        r"(?:" + _LANG_SEP + r"|&|\+)"
        r"(?:ja|jp|jpn|jap|chs|cht|sc|tc|gb|big5)"
        r"|(?:ja|jp|jpn|jap)(?:" + _LANG_SEP + r"|&|\+)"
        r"(?:cn|tw|sc|tc|chs|cht|gb|big5)"
        r"|jp" + _LANG_SEP + r"?(?:sc|tc|chs|cht|gb|big5)"
        r"|zh" + _LANG_SEP + r"?(?:cn|tw|hans|hant|sc|tc)"
        r"|chs|cht|sc|tc|jpn?|jap|ja|eng?|gb|big5"
        r"|简体|繁体|简日|繁日|简繁日|简繁|简|繁|双语|中字|中英|英字"
        r")(?=[.\-_&+]|$)")

    @classmethod
    def _lang_suffix(cls, stem: str) -> str:
        """提取字幕的语言标记，保留在文件名末尾。"""
        tags = cls._LANG_TAG_RE.findall(stem or "")
        return tags[-1] if tags else ""

    # 语言标记 → 简洁中文名（优先用中文，便于一眼区分）
    _LANG_SIMPLE = {
        "jp_s": "简日", "jp_t": "繁日",
        "zh_s": "简体", "zh_t": "繁体",
        "ja_only": "日语", "unknown": "",
    }
    # 原始标记 → 类别（自定义语言标签时用）
    _LANG_TAG_TO_KIND = {
        "jpsc": "jp_s", "jps": "jp_s", "简日": "jp_s", "简繁日": "jp_s",
        "jptc": "jp_t", "jpt": "jp_t", "繁日": "jp_t",
        "chs": "zh_s", "sc": "zh_s", "zh-cn": "zh_s",
        "zh-hans": "zh_s", "简": "zh_s", "简体": "zh_s",
        "gb": "zh_s", "gbk": "zh_s",
        "cht": "zh_t", "tc": "zh_t", "zh-tw": "zh_t",
        "zh-hant": "zh_t", "繁": "zh_t", "繁体": "zh_t",
        "big5": "zh_t",
        "jpn": "ja_only", "jap": "ja_only", "ja": "ja_only",
        "jp": "ja_only",
    }

    @classmethod
    def _simple_lang_label(cls, stem: str,
                           custom: Optional[dict] = None) -> str:
        """把字幕的语言标记变成简洁中文（简日 / 繁日 / 简体 / 繁体 / 日语）。

        custom 可覆盖：{原始标记: 自定义显示}，来自预览窗口的人工修改。
        """
        raw = cls._lang_suffix(stem)
        if not raw:
            return ""
        if custom:
            key = raw.lstrip(".-").lower()
            for k, v in custom.items():
                if str(k).lower() == key and v:
                    return str(v)
        kind = cls._subtitle_kind(stem)
        return cls._LANG_SIMPLE.get(kind, raw.lstrip(".-"))

    @classmethod
    def _subtitle_new_name(cls, video_stem: str, old_stem: str,
                           ext: str,
                           custom: Optional[dict] = None) -> str:
        """字幕文件名 = 视频名（去掉规格）+ .语言标记 + 扩展名。

        要求（用户明确）：字幕名要简洁——除了与视频相同的部分，
        只加「语言 / 双语」标记，其他一概不留
        （不带画质规格、不带发布组、不带年份）。
        """
        base = str(video_stem or "")
        # 去掉末尾的 [规格] 以及 .规格 形式
        base = re.sub(r"\s*\[[^\]]*\]\s*$", "", base).rstrip(" .")
        label = cls._simple_lang_label(old_stem, custom)
        tail = f".{label}" if label else ""
        return base + tail + str(ext or "")

    # ---- 多字幕机制 --------------------------------------------------
    # 一集有 2 份及以上字幕时，不自动勾选，交给用户确认后再重命名。
    _MULTI_SUB_MODES = {
        # 简日 / 繁日 双语（喵萌奶茶屋等常用 JPSC / JPTC）
        "jp_bilingual": "简繁双语（简日 + 繁日）",
        # 纯简繁（chs / cht / 简 / 繁）
        "zh_bilingual": "简繁双体（简体 + 繁体）",
        # 上面两类同时存在，还多一份纯日语
        "triple": "三字幕（简日 / 繁日 / 纯日语）",
        # 无法归类的多份
        "other": "多份字幕（需人工确认）",
    }

    @classmethod
    def _subtitle_kind(cls, stem: str) -> str:
        """判断一份字幕属于哪一类（用于多字幕模式识别）。

        返回：jp_s | jp_t | zh_s | zh_t | ja_only | unknown

        注意：sc / chs / zh-Hans / 简 / 简体 都是「简体」的等价写法，
        zh-TW / cht / 繁 都是「繁体」。同一集里出现 zh-Hans 和 sc
        只是叫法不同，不算「多份不同字幕」。

        「简体中文 + 日语」的组合有两种常见写法，都要认全：
          · 前后缀型：JPSC / JPTC / 简日 / 繁日
          · 双段型：CN-ja / TW-ja / SC-JP / ja-CN
        后者以前只取到尾巴上的 ja，会让 CN-ja 与 TW-ja 都变成「日语」
        而互相覆盖。
        """
        tag = cls._lang_suffix(stem).lower()
        for sep in ("_", "&", "+", "."):
            tag = tag.replace(sep, "-")
        if not tag:
            return "unknown"
        plain = tag.lstrip(".-")
        # 简日 / 繁日 / JPSC / JPTC
        if plain in ("jpsc", "jp-sc", "jps", "简日", "简繁日"):
            return "jp_s"
        if plain in ("jptc", "jp-tc", "jpt", "繁日"):
            return "jp_t"
        # 双段型：CN-ja（简中+日语）、TW-ja（繁中+日语）。
        # 也覆盖 zh_CN-ja → zh-cn-ja、zh-Hans-ja 这类带语言前缀的写法：
        # 先把纯 "zh" 段排除，剩下的首尾两段才是有意义的简繁/日语标记。
        parts = [p for p in plain.split("-") if p]
        if len(parts) >= 2:
            zh_s_set = {"cn", "sc", "chs", "gb", "hans"}
            zh_t_set = {"tw", "tc", "cht", "big5", "hant"}
            ja_set = {"ja", "jp", "jpn", "jap"}
            cand = [p for p in parts if p != "zh"] or parts
            a, b = cand[0], cand[-1]
            for zh, other in ((a, b), (b, a)):
                if other in ja_set:
                    if zh in zh_s_set:
                        return "jp_s"
                    if zh in zh_t_set:
                        return "jp_t"
        # 纯简 / 纯繁（等价写法归一到同一类）
        if plain in ("chs", "sc", "zh-cn", "zh-hans", "简", "简体",
                     "gb", "gbk"):
            return "zh_s"
        if plain in ("cht", "tc", "zh-tw", "zh-hant", "繁", "繁体",
                     "big5"):
            return "zh_t"
        # 纯日语
        if plain in ("jpn", "jap", "ja", "jp"):
            return "ja_only"
        return "unknown"

    @classmethod
    def _distinct_sub_kinds(cls, kinds: list[str]) -> set[str]:
        """一次的多份字幕里，真正「不同」的语言有几种。"""
        return {k for k in kinds if k != "unknown"}

    @classmethod
    def _detect_multi_sub_mode(cls, kinds: list[str]) -> str:
        """根据一集字幕的类别，判断属于哪种多字幕模式。"""
        s = set(kinds)
        if {"jp_s", "jp_t"} <= s:
            # 还多一份纯日语 → 三字幕
            if "ja_only" in s:
                return "triple"
            return "jp_bilingual"
        if {"zh_s", "zh_t"} <= s:
            if "ja_only" in s:
                return "triple"
            return "zh_bilingual"
        if "ja_only" in s and (s & {"jp_s", "jp_t", "zh_s", "zh_t"}):
            return "triple"
        return "other"

    @staticmethod
    def _ep_key(entry: FileEntry) -> tuple:
        """给视频/字幕归集到「同一集」用的键。"""
        season = entry.parsed.season
        if season is None:
            season = entry.folder_season
        return (season, entry.parsed.episode)

    def _sidecar_ops(self, sidecars: list[FileEntry],
                     video_map: list[tuple[FileEntry, str, str]]
                     ) -> tuple[list[RenameOp], list[str]]:
        ops: list[RenameOp] = []
        notes: list[str] = []
        by_parent: dict[str, list[tuple[FileEntry, str, str]]] = {}
        by_number: dict[int, list[tuple[FileEntry, str, str]]] = {}
        for e, old_stem, new_stem in video_map:
            by_parent.setdefault(e.item.parent_id, []).append((e, old_stem, new_stem))
            if re.fullmatch(r"\d{1,6}", e.item.stem.strip()):
                by_number.setdefault(int(e.item.stem), []).append(
                    (e, old_stem, new_stem))
        unmatched = 0
        # 多字幕机制：先把字幕按「集」归集，再决定是自动重命名还是
        # 交给用户确认（同一集 2 份及以上一律不自动勾选）。
        multi_groups: dict[tuple, list] = {}
        for sub in sidecars:
            old_stem = sub.item.stem
            match = None
            suffix = ""
            sub_season = sub.parsed.season if sub.parsed.season is not None \
                else sub.folder_season
            sub_ep = sub.parsed.episode
            if sub_ep is None:
                # 01.chs.ass / Show 01.chs.ass 这类字幕名
                mep = re.search(
                    r"(?:^|[.\-_])(\d{1,4})(?:v\d+)?(?=[.\-_]|$)", old_stem)
                if not mep:
                    # ReinForce 等字幕组：... Grace Note~ 00 (BDRip...).sc.sup
                    mep = re.search(
                        r"(?:^|[\s._\-])(\d{1,3})(?=\s*[\[(（])",
                        old_stem)
                if not mep:
                    # VCB 等字幕组：[05(New Angle Ver.)] / [11][Ma10p_1080p]
                    mep = re.search(
                        r"(?:^|\[\s*)(\d{1,3})(?:v\d+)?(?=\s*[\]\[(（])",
                        old_stem)
                if mep:
                    sub_ep = int(mep.group(1))

            def video_season(e: FileEntry) -> Optional[int]:
                return e.parsed.season if e.parsed.season is not None \
                    else e.folder_season

            def season_ok(e: FileEntry) -> bool:
                if sub_season is None:
                    # 没有季标记的字幕优先匹配正片，避免把 01 配到
                    # S00E01 特别篇；只有找不到正片时才在下面兜底匹配特别篇。
                    v = video_season(e)
                    return v is None or v != 0
                v = video_season(e)
                return v is None or v == sub_season

            # 同目录：前缀匹配
            for e, vstem, nstem in by_parent.get(sub.item.parent_id, []):
                if old_stem == vstem:
                    match, suffix = (e, nstem), ""
                    break
                if old_stem.startswith(vstem + "."):
                    match, suffix = (e, nstem), old_stem[len(vstem):]
                    break
            # 原盘编号：ass/00001.ass ↔ 00001.m2ts，按原始数字名匹配
            mnum = re.match(r"^(\d{1,6})(?=[.\-_]|$)", old_stem)
            if match is None and mnum:
                num = int(mnum.group(1))
                cands = by_number.get(num, [])
                if cands:
                    same = [c for c in cands
                            if c[0].item.parent_id == sub.item.parent_id]
                    pool = same or cands
                    if len(pool) == 1:
                        match = (pool[0][0], pool[0][2])
                        suffix = self._lang_suffix(old_stem)
            # 字幕名是 00：对应原 SxxE00，已映射到第 0 季特别篇
            if match is None and sub_ep == 0:
                pool = [(e, vstem, nstem) for e, vstem, nstem in video_map
                        if getattr(e, "special_zero", False)]
                if len(pool) == 1:
                    match = (pool[0][0], pool[0][2])
                    suffix = self._lang_suffix(old_stem)
            # 字幕目录：按集数匹配（字幕名可能只有 01.chs）
            if match is None and sub.container is not None and \
                    is_subs_dir(sub.container.name) and sub_ep is not None:
                for e, vstem, nstem in video_map:
                    if e.parsed.episode == sub_ep and season_ok(e):
                        match, suffix = (e, nstem), self._lang_suffix(old_stem)
                        break
            # 同目录/字幕目录：按“集数”兜底（字幕名可能比视频短很多）
            if match is None and sub_ep is not None:
                for e, vstem, nstem in video_map:
                    if e.parsed.episode != sub_ep or not season_ok(e):
                        continue
                    same_parent = e.item.parent_id == sub.item.parent_id
                    in_subs = (sub.container is not None and
                               is_subs_dir(sub.container.name))
                    if same_parent or in_subs:
                        match, suffix = (e, nstem), self._lang_suffix(old_stem)
                        break
            # 只有特别篇的剧集：字幕没有季标记时，最后再允许匹配第 0 季
            if match is None and sub_ep is not None and sub_season is None \
                    and sub.container is not None and \
                    is_subs_dir(sub.container.name):
                for e, vstem, nstem in video_map:
                    if e.parsed.episode == sub_ep and video_season(e) == 0:
                        match = (e, nstem)
                        suffix = self._lang_suffix(old_stem)
                        break
            if match is None:
                unmatched += 1
                continue
            # 字幕名 = 视频新名（不含扩展名）的「标题 + 集号」部分
            #        + 副标题 + 语言标记 + 扩展名
            # 这样简日/繁日（JPSC/JPTC）不会互相覆盖，也保留分集标题。
            new_name = self._subtitle_new_name(
                match[1], old_stem, sub.item.ext_raw)
            ep_key = self._ep_key(match[0])
            multi_groups.setdefault(ep_key, []).append(
                (sub, old_stem, new_name))
        # ---- 多字幕机制：同一集有多份字幕时不自动勾选 ----
        # 单份字幕照旧自动重命名；2 份及以上一律交给用户确认，
        # 避免把简日/繁日/纯日语混成一份或互相覆盖。
        for ep_key, items in multi_groups.items():
            kinds = [self._subtitle_kind(old) for _s, old, _n in items]
            distinct = self._distinct_sub_kinds(kinds)
            # 只有「同一份字幕被复制成多份」或「不同语言」才算多字幕。
            # 若这一集的字幕全都归到同一种语言（如 sc 与 zh-Hans 都是
            # 简体），按单份处理，照常重命名。
            if len(items) == 1 or len(distinct) <= 1:
                for sub, _old, new_name in items:
                    if sub.item.name != new_name:
                        ops.append(RenameOp(
                            fid=sub.item.fid, old_name=sub.item.name,
                            new_name=new_name, is_dir=False,
                            role="subtitle",
                            parent_id=sub.item.parent_id))
                continue
            # 多份且语言不同：只登记、不生成 op；由 UI 触发多字幕机制
            mode = self._detect_multi_sub_mode(kinds)
            for sub, _old, _new in items:
                self._pending_multi_subs.append({
                    "fid": sub.item.fid,
                    "old_name": sub.item.name,
                    "parent_id": sub.item.parent_id,
                    "kind": self._subtitle_kind(_old),
                    "episode": ep_key,
                    "mode": mode,
                })
        if unmatched:
            notes.append(f"{unmatched} 个字幕/音轨文件无法对应到视频，已保持原名。")
        return ops, notes
