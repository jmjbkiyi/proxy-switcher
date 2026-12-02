"""通用工具：UTF-8 BOM 安全读取、原子写入、密钥脱敏、URL 规整、节点智能过滤与模糊匹配。"""
from __future__ import annotations

import os
import re
import shutil
import tempfile
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

# --------------------------------------------------------------------------- #
# 文件安全读写与 Python 3.12+ PermissionError 安全探测
# --------------------------------------------------------------------------- #
def safe_exists(path: str | Path | None) -> bool:
    """安全判断路径是否存在（Python 3.12+ 中 Path.exists() 遇到 WinError 5 拒绝访问会直接抛异常）。"""
    if not path:
        return False
    try:
        return Path(path).exists()
    except OSError:
        return False


def safe_is_file(path: str | Path | None) -> bool:
    """安全判断路径是否为普通文件（吞掉沙箱或跨用户目录的 PermissionError）。"""
    if not path:
        return False
    try:
        return Path(path).is_file()
    except OSError:
        return False


def check_file_accessible(path: str | Path | None) -> tuple[bool, str | None]:
    """检查文件是否存在且可访问，返回 (ok, reason)。区分『不存在』与『权限拒绝』。"""
    if not path or not str(path).strip():
        return False, "路径为空"
    try:
        p = Path(path)
        if p.is_file():
            return True, None
        return False, f"文件不存在：{path}"
    except PermissionError as e:
        return False, f"当前环境无权限访问路径 {path}（{e}）"
    except OSError as e:
        return False, f"无法访问路径 {path}（{e}）"


def read_text_utf8(path: Path) -> str | None:
    """读取文本文件，兼容 UTF-8 与 UTF-8 BOM（Windows 记事本/PS5 常见）。"""
    try:
        return path.read_text(encoding="utf-8-sig")
    except Exception:
        return None


def atomic_write_text(
    path: Path,
    content: str,
    *,
    backup_suffix: str | None = None,
    encoding: str = "utf-8",
) -> None:
    """原子写入文本文件：先可选备份，再写同目录临时文件并 os.replace，防止中途强杀导致文件截断为 0 字节。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if backup_suffix and path.exists():
        try:
            shutil.copy2(path, path.with_name(path.name + backup_suffix))
        except Exception:
            pass

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="\n") as f:
            f.write(content)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
    except BaseException:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


# --------------------------------------------------------------------------- #
# 密钥脱敏（防止明文 secret 泄露到云端大模型上下文或日志）
# --------------------------------------------------------------------------- #
def mask_secret(s: str | None) -> str:
    if not s:
        return "(空)"
    if len(s) <= 6:
        return "***"
    return s[:2] + "***" + s[-2:]


def redact_secrets(obj: Any) -> Any:
    """递归拷贝数据结构并将所有名为 'secret' 的字符串字段脱敏。"""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if k == "secret" and isinstance(v, str):
                out[k] = mask_secret(v) if v else ""
            else:
                out[k] = redact_secrets(v)
        return out
    if isinstance(obj, list):
        return [redact_secrets(item) for item in obj]
    return obj


# --------------------------------------------------------------------------- #
# External Controller URL 规整与拆解（兼容 0.0.0.0 / :9090 / IPv6）
# --------------------------------------------------------------------------- #
def normalize_controller_url(raw: str | None, default_port: int = 9090) -> str:
    """将各种形式的 external-controller 值规整为客户端可连接的 http(s)://host:port。

    Windows 下向 0.0.0.0 或空 host 发起 TCP 连接会报 WinError 10049，必须规整为 127.0.0.1（或 [::1]）。
    """
    s = (raw or "").strip().strip("\"'").rstrip("/")
    if not s:
        return ""
    if not re.match(r"^https?://", s, flags=re.IGNORECASE):
        s = f"http://{s}"

    # 处理 http://:9090 这种省略 host 的写法
    m_empty_host = re.match(r"^(https?://):(\d+)(/.*)?$", s, flags=re.IGNORECASE)
    if m_empty_host:
        return f"{m_empty_host.group(1).lower()}127.0.0.1:{m_empty_host.group(2)}"

    parsed = urlparse(s)
    scheme = (parsed.scheme or "http").lower()
    host = parsed.hostname or "127.0.0.1"
    try:
        port = parsed.port
    except ValueError:
        port = default_port
    if port is None:
        port = 443 if scheme == "https" else (80 if parsed.hostname else default_port)

    if host in ("0.0.0.0", ""):
        host = "127.0.0.1"
    elif host == "::":
        host = "::1"

    if ":" in host and not host.startswith("["):
        return f"{scheme}://[{host}]:{port}"
    return f"{scheme}://{host}:{port}"


def split_controller_url(url: str | None, default_port: int = 9090) -> tuple[str, int]:
    """从 controller URL 拆出可连接的 (host, port)，支持 IPv4 / localhost / IPv6。"""
    norm = normalize_controller_url(url, default_port=default_port)
    if not norm:
        return "127.0.0.1", default_port
    parsed = urlparse(norm)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else default_port)
    return host, int(port)


# --------------------------------------------------------------------------- #
# 节点过滤、地区识别与模糊匹配（专为 AI Agent 调用设计）
# --------------------------------------------------------------------------- #
BUILTIN_NODES = frozenset({"DIRECT", "REJECT", "REJECT-DROP", "PASS", "COMPATIBLE"})

_INFO_NODE_RE = re.compile(
    r"(剩余流量|距离下次|套餐到期|到期时间|过期时间|有效期限|流量重置|重置剩余|"
    r"最新网址|备用网址|官网地址|官方网站|官网[:：]|网址[:：]|客服|公告|通知|"
    r"群组|频道|Telegram群|TG群|订阅更新|请更新订阅|节点故障|禁止BT|"
    r"Traffic\s*[:：]|Expire\s*[:：]|Reset\s*[:：]|Website\s*[:：])",
    re.IGNORECASE,
)


def is_builtin_node(name: str) -> bool:
    return name.strip().upper() in BUILTIN_NODES


def is_info_node(name: str) -> bool:
    """判断是否为机场塞在列表顶部的『剩余流量 / 到期时间 / 官网』等假节点。"""
    if is_builtin_node(name):
        return True
    return bool(_INFO_NODE_RE.search(name))


# 地区别名映射：(短英文词需边界匹配, 子串/中文/旗帜词可直接包含匹配)
REGION_RULES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "HK": (("hk", "hkg"), ("香港", "hong kong", "hongkong", "🇭🇰")),
    "TW": (("tw", "tpe"), ("台湾", "台灣", "台北", "新北", "彰化", "taiwan", "taipei", "🇹🇼")),
    "JP": (("jp", "nrt", "kix", "tyo"), ("日本", "东京", "大阪", "名古屋", "埼玉", "japan", "tokyo", "osaka", "🇯🇵")),
    "SG": (("sg", "sin"), ("新加坡", "狮城", "singapore", "🇸🇬")),
    "US": (("us", "usa", "lax", "sjc", "sea", "ord", "iad", "nyc"), ("美国", "美國", "洛杉矶", "圣何塞", "西雅图", "硅谷", "芝加哥", "纽约", "达拉斯", "united states", "america", "🇺🇸")),
    "KR": (("kr", "icn", "sel"), ("韩国", "韓國", "首尔", "釜山", "春川", "korea", "seoul", "🇰🇷")),
    "UK": (("uk", "gbr", "lon", "lhr"), ("英国", "英國", "伦敦", "united kingdom", "britain", "london", "🇬🇧")),
    "DE": (("de", "deu", "fra"), ("德国", "德國", "法兰克福", "germany", "frankfurt", "🇩🇪")),
    "FR": (("fr", "fra_paris", "cdg"), ("法国", "法國", "巴黎", "france", "paris", "🇫🇷")),
    "CA": (("ca", "can", "yyz", "yvr"), ("加拿大", "多伦多", "温哥华", "canada", "toronto", "vancouver", "🇨🇦")),
    "AU": (("au", "aus", "syd", "mel"), ("澳大利亚", "澳洲", "悉尼", "墨尔本", "australia", "sydney", "🇦🇺")),
    "NL": (("nl", "nld", "ams"), ("荷兰", "荷蘭", "阿姆斯特丹", "netherlands", "amsterdam", "🇳🇱")),
    "IN": (("ind", "bom"), ("印度", "孟买", "india", "mumbai", "🇮🇳")),
    "RU": (("ru", "rus", "mow"), ("俄罗斯", "俄羅斯", "莫斯科", "russia", "moscow", "🇷🇺")),
    "TR": (("tr", "tur", "ist"), ("土耳其", "伊斯坦布尔", "turkey", "istanbul", "🇹🇷")),
}


def resolve_region_code(region_query: str) -> str | None:
    """把用户输入的地区词（如 'JP' / '日本' / '🇯🇵' / '狮城' / '美国'）解析为标准地区码。"""
    q = normalize_name(region_query)
    if not q:
        return None
    upper = q.upper()
    if upper in REGION_RULES:
        return upper
    for code, (short_tokens, substr_tokens) in REGION_RULES.items():
        if q in short_tokens:
            return code
        for st in substr_tokens:
            if normalize_name(st) == q or q in normalize_name(st) and len(q) >= 2:
                return code
    return None


def matches_region(node_name: str, region_query: str) -> bool:
    """判断节点名称是否属于指定地区（支持代码/中文/英文/机场三字码/国旗 Emoji）。"""
    if not region_query:
        return True
    code = resolve_region_code(region_query)
    if code is None:
        # 未知自定义地区词，回退归一化子串匹配
        return normalize_name(region_query) in normalize_name(node_name)

    short_tokens, substr_tokens = REGION_RULES[code]
    lower_raw = node_name.lower()
    norm_node = normalize_name(node_name)

    for sub in substr_tokens:
        if sub.lower() in lower_raw or normalize_name(sub) in norm_node:
            return True
    for tok in short_tokens:
        # 英文缩写使用非字母边界匹配，避免 'us' 误匹配 'plus'/'australia'
        if re.search(rf"(?<![a-z]){re.escape(tok)}(?![a-z])", norm_node):
            return True
    return False


def normalize_name(text: str) -> str:
    """归一化名称：NFKC 兼容分解、剥离 Emoji 变体选择符与零宽连接符、合并空白并转小写。"""
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", text)
    # 剥离常见不可见修饰符（Emoji 变体选择符 FE0E/FE0F、零宽字符）
    s = re.sub(r"[\ufe0e\ufe0f\u200b\u200c\u200d\ufeff]", "", s)
    s = re.sub(r"\s+", " ", s).strip().lower()
    return s


def fuzzy_resolve(query: str, candidates: list[str]) -> tuple[str | None, list[str]]:
    """在候选列表中解析 query：
    返回 (唯一命中项, 匹配候选列表)。
    优先级：精确匹配 > 归一化精确匹配 > 归一化唯一子串 > 多关键词全部包含唯一命中。
    """
    if not query or not candidates:
        return None, []

    # 1. 精确匹配
    if query in candidates:
        return query, [query]

    nq = normalize_name(query)
    if not nq:
        return None, []

    norm_map = [(c, normalize_name(c)) for c in candidates]

    # 2. 归一化全等匹配
    exact_norm = [c for c, nc in norm_map if nc == nq]
    if len(exact_norm) == 1:
        return exact_norm[0], exact_norm
    if len(exact_norm) > 1:
        return None, exact_norm

    # 3. 归一化子串包含
    sub_hits = [c for c, nc in norm_map if nq in nc]
    if len(sub_hits) == 1:
        return sub_hits[0], sub_hits
    if len(sub_hits) > 1:
        return None, sub_hits

    # 4. 空格分词全部命中（例如 "美国 x2" 匹配 "🇺🇸 DMIT-美国1 | x2"）
    tokens = [t for t in nq.split(" ") if t]
    if len(tokens) > 1:
        tok_hits = [c for c, nc in norm_map if all(t in nc for t in tokens)]
        if len(tok_hits) == 1:
            return tok_hits[0], tok_hits
        if len(tok_hits) > 1:
            return None, tok_hits

    return None, []
