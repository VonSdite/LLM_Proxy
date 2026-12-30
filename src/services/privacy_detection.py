"""出站文本识别规则，所有位置均为原文字符偏移。"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Iterator
from dataclasses import dataclass

PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)
SSH_KEY_RE = re.compile(r"\bssh-(?:rsa|dss|ed25519|ecdsa)\s+[A-Za-z0-9+/=]{40,}")
JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b")
COMMON_SECRET_RE = re.compile(
    r"\b(?:"
    r"sk-(?:proj-)?[A-Za-z0-9_-]{16,}|"
    r"sk-ant-[A-Za-z0-9_-]{16,}|"
    r"AIza[0-9A-Za-z_-]{30,}|"
    r"AKIA[0-9A-Z]{16}|"
    r"ASIA[0-9A-Z]{16}|"
    r"gh[pousr]_[A-Za-z0-9_]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|"
    r"[spr]k_(?:live|test)_[A-Za-z0-9]{16,}|"
    r"glpat-[A-Za-z0-9_-]{20,}|"
    r"hf_[A-Za-z0-9]{30,}|"
    r"npm_[A-Za-z0-9]{30,}|"
    r"xox[abprs]-[0-9A-Za-z-]{10,}|"
    r"SG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}|"
    r"ya29\.[A-Za-z0-9_-]{20,}|"
    r"[0-9]{8,10}:AA[A-Za-z0-9_-]{30,}"
    r")\b"
)
WEBHOOK_URL_RE = re.compile(
    r"(?i)https://(?:"
    r"hooks\.slack\.com/services/[A-Za-z0-9+/_-]{20,}"
    r"|(?:canary\.|ptb\.)?discord(?:app)?\.com/api/webhooks/[0-9]{10,}/[A-Za-z0-9_-]{20,}"
    r")"
)
HEADER_SECRET_RE = re.compile(
    r"(?im)\b(?P<name>authorization|cookie|set-cookie|api-key|x-api-key|x-goog-api-key|"
    r"x-auth-token|x-session-token)\s*:\s*(?P<value>[^\r\n]+)"
)
# 连接串/URL 内嵌凭据（scheme://user:pass@host）。占位符吞掉结尾的 @，避免邮箱正则二次吞并主机名。
# 每段连续的协议名字符只尝试一次。保留开头的标点和数字，避免在长标识符内逐字回溯。
URL_CREDENTIALS_RE = re.compile(
    r"(?<![A-Za-z0-9+.\-])(?P<scheme>[0-9+.\-]*+[A-Za-z][A-Za-z0-9+.\-]*+://)(?P<userinfo>[^\s/?#]*)@"
)
AUTH_SCHEME_SECRET_RE = re.compile(
    r"(?i)\b(?P<prefix>(?:bearer|basic)\s+)(?P<value>[A-Za-z0-9._~+/=-]{16,})(?![A-Za-z0-9._~+/=-])"
)
CLI_SECRET_RE = re.compile(
    r"(?i)(?P<prefix>(?:"
    r"(?:curl|wget)\s+(?:\S+\s+)*?(?:-u|--user)\s+['\"]?(?![^\s'\"]*//)(?=[^\s'\"]*[:@])"
    r"|sshpass\s+(?:\S+\s+)*?-p\s+['\"]?"
    r"|mysql(?:dump)?\s+(?:\S+\s+)*?-p(?=\S)"
    r"))(?P<value>[^\s'\"]{3,})"
)
# 分页游标类 token 参数不是凭据，赋值时不脱敏。
ASSIGNMENT_PAGINATION_TOKEN_PREFIXES = frozenset(
    {"next", "page", "continue", "continuation", "cursor", "verify", "resume"}
)
ASSIGNMENT_SECRET_RE = re.compile(
    r"(?i)(?P<prefix>(?:"
    # 自然语言形式：关键词 + 分隔符（允许 是/为 后再跟冒号、逗号等组合分隔符）
    r"\b(?:"
    r"password|passwd|pwd|api[_\s-]?key|access[_\s-]?key(?:[_\s-]?id)?|"
    r"secret(?:[_\s-]?key)?|secret[_\s-]?access[_\s-]?key|client[_\s-]?secret|"
    r"refresh[_\s-]?token|access[_\s-]?token|id[_\s-]?token|session(?:[_\s-]?id)?|"
    r"auth[_\s-]?token|account[_\s-]?key|token|ak|sk"
    r")\b"
    r"(?:\s*+(?:[:=：>＝]|是|为)(?:\s++|[：:=,，>＝])*|\s++(?:is|as|为|是)?\s*+)"
    r"|"
    # 环境变量/复合标识符形式：DB_PASSWORD=、AWS_SECRET_ACCESS_KEY= 等。
    # 词边界保证 X_PASSWORD_FILE 这类带后缀的变量不被误伤；ak/sk 太短，只保留上面的词边界形式。
    r"\b(?=[A-Za-z0-9_]*+\s*+[=：:＝])[A-Za-z0-9_]*(?:"
    r"password|passwd|pwd|api[_]?key|access[_]?key(?:[_]?id)?|"
    r"secret(?:[_]?key)?|secret[_]?access[_]?key|client[_]?secret|"
    r"refresh[_]?token|access[_]?token|id[_]?token|session(?:[_]?id)?|"
    r"auth[_]?token|account[_]?key|database[_]?url|db[_]?url|"
    r"authorization|credentials?|cookie|token"
    r")\b\s*+[=：:＝]\s*+"
    r"|"
    r"(?:密码|口令|密钥|令牌)"
    r"(?:\s*+(?:[:=：>＝]|是|为)(?:\s++|[：:=,，>＝])*|\s++(?:is|as|为|是)?\s*+)"
    r")\s*[\"'“‘]?)"
    r"(?P<value>(?:[^\s\"'“”‘’<>，。；：、,;()[\]{}]{3,}|(?<=[\"'“‘])[^\r\n]))"
)
# 邮箱候选失败时跳过整段本地名，不从每个点号、连字符后的词边界重复扫描同一段。
EMAIL_RE = re.compile(
    r"(?a)\b(?:(?P<address>[A-Za-z0-9._%+-]++@(?!-?\d+x\.)[A-Za-z0-9.-]+\.[A-Za-z]{2,63}\b)|[A-Za-z0-9._%+-]++)"
)
# 数字边界同时排除小数（0.13812345678）和小数尾巴（13812345678.5）。
PHONE_RE = re.compile(r"(?<!\d)(?<!\d\.)(?:\+?86[-\s]?)?1[3-9]\d[-\s]?\d{4}[-\s]?\d{4}(?!\d)(?!\.?\d)")
ID_CARD_RE = re.compile(
    r"(?<![0-9Xx])[1-9]\d{5}(?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[0-9Xx](?!\d)"
)
# 银行卡候选：15-19 位数字，允许空格/连字符分组，命中后还需通过 Luhn 校验以降低订单号误伤。
BANK_CARD_CANDIDATE_RE = re.compile(r"(?<!\d)\d(?:[ -]?\d){14,18}(?!\d)")
IPV4_RE = re.compile(r"(?<![A-Za-z0-9_.-])(?:\d{1,3}\.){3}\d{1,3}(?![A-Za-z0-9_.-])")
IPV6_CANDIDATE_RE = re.compile(r"(?<![A-Za-z0-9_:])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![A-Za-z0-9_:])")

SENSITIVE_FIELD_COMPACT_NAMES = {
    "ak",
    "apikey",
    "accesskey",
    "accesskeyid",
    "accountkey",
    "authorization",
    "auth",
    "authtoken",
    "basicauth",
    "bearer",
    "clientsecret",
    "connectionstring",
    "cookie",
    "credential",
    "credentials",
    "databaseurl",
    "dburl",
    "idtoken",
    "pass",
    "passphrase",
    "password",
    "passwd",
    "privatekey",
    "pwd",
    "refreshtoken",
    "secret",
    "secretaccesskey",
    "secretkey",
    "session",
    "sessionid",
    "sk",
    "token",
    "webhook",
    "webhookurl",
    "otp",
    "verificationcode",
    "onetimecode",
    "验证码",
}
SENSITIVE_FIELD_KEYWORDS = (
    "password",
    "passwd",
    "passphrase",
    "secret",
    "api_key",
    "apikey",
    "access_key",
    "accesskey",
    "account_key",
    "accountkey",
    "private_key",
    "token",
    "authorization",
    "cookie",
    "credential",
    "session",
    "basic_auth",
    "database_url",
    "databaseurl",
    "db_url",
    "webhook",
    "密码",
    "口令",
    "密钥",
    "令牌",
)
# 含 token/session 等关键词但语义上是采样参数的请求字段，不作为敏感字段处理。
SAFE_FIELD_COMPACT_NAMES = frozenset(
    {
        "maxtokens",
        "maxtoken",
        "maxoutputtokens",
        "maxcompletiontokens",
        "numtokens",
        "tokenlimit",
        "budgettokens",
        "tokencount",
        "tokenizer",
        "tokenbudget",
        "sessiontimeout",
        "inputtokens",
        "outputtokens",
        "totaltokens",
        "prompttokens",
        "completiontokens",
        "cachereadinputtokens",
        "cachecreationinputtokens",
        "maxtokenstogenerate",
    }
)


def _is_prose_like_assignment(prefix: str, value: str) -> bool:
    """判断赋值命中是否更像普通文本而非口令，避免误伤。

    英文关键词后跟纯字母词（Password Policy、token: string、session: timeout）
    或分页游标（next_token=）时跳过；中文关键词和 X_PASSWORD= 强赋值不受影响。
    """
    if re.fullmatch(r"(?i)token\s*:\s*", prefix) and value.isdecimal() and len(value) <= 5:
        return True
    # 句尾标点会被值字符集吞进来，判断前先剥掉。
    if not value.rstrip(".,;:!?").isalpha():
        return False
    if any(keyword in prefix for keyword in ("密码", "口令", "密钥", "令牌")):
        return False
    if prefix.rstrip(" \t\r\n\"'").endswith(("=", "＝")):
        return False
    return True


def _is_pagination_cursor_assignment(prefix: str) -> bool:
    identifier = re.split(r"[=：:＝>]", prefix, maxsplit=1)[0]
    normalized = re.sub(r"[^a-z0-9]", "", identifier.lower())
    return any(normalized == f"{name}token" for name in ASSIGNMENT_PAGINATION_TOKEN_PREFIXES)


def _luhn_valid(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        digit = ord(char) - ord("0")
        if index % 2:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


def is_sensitive_field_name(field_name: str) -> bool:
    normalized = _normalize_field_name(field_name)
    if normalized in SAFE_FIELD_COMPACT_NAMES:
        return False
    if normalized in SENSITIVE_FIELD_COMPACT_NAMES:
        return True
    lower_name = str(field_name or "").strip().lower()
    return any(keyword in lower_name for keyword in SENSITIVE_FIELD_KEYWORDS)


def kind_for_field(field_name: str) -> str:
    normalized = _normalize_field_name(field_name)
    if normalized in {"otp", "verificationcode", "onetimecode"} or "验证码" in field_name:
        return "otp"
    if "cookie" in normalized:
        return "cookie"
    if (
        "password" in normalized
        or "passwd" in normalized
        or "pwd" in normalized
        or normalized in {"pass", "passphrase"}
        or "密码" in field_name
        or "口令" in field_name
    ):
        return "password"
    if "authorization" in normalized or normalized == "auth":
        return "authorization"
    if "token" in normalized or "令牌" in field_name:
        return "token"
    if "key" in normalized or normalized in {"ak", "sk"} or "密钥" in field_name:
        return "secret"
    if "session" in normalized:
        return "session"
    return "secret"


def _normalize_field_name(field_name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(field_name or "").lower())


# 引号边界使用原文字符坐标，包含空格和 JSON 转义时也只替换值。
_QUOTED_ASSIGNMENT = re.compile(
    r"""(?P<quote>["'])(?P<field>[\w .-]{1,80})(?P=quote)\s*[:=]\s*"""
    r"""(?:"(?P<double>(?:\\.|[^"\\])*)"|'(?P<single>(?:\\.|[^'\\])*)'|(?P<number>-?\d+(?:\.\d+)?))"""
)
_QUOTED_VALUE = re.compile(r"""(?:"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*'|“[^”\r\n]*”|‘[^’\r\n]*’)""")
_GROUPED_ID = re.compile(r"(?<![0-9Xx])\d{6}[ -]\d{8}[ -]\d{3}[\dXx](?!\d)")
_CONTACT_NAME = re.compile(r"(?:姓名|收件人|联系人)[：:= \t]*([\u4e00-\u9fff·]{2,5})(?=[，,；;。\s]|$)")
_ADDRESS = re.compile(r"(?:地址|住址|居住地)[：:= \t]*([^，,；;。\s]{4,96})(?=[，,；;。\s]|$)")
_ONE_TIME_CODE = re.compile(
    r"(?i)(?:验证码|校验码|动态码|一次性密码|\botp\b|\bverification code\b)[ ：:=为是\t]*(\d{4,8})(?!\d)"
)
_QUERY_SECRET = re.compile(
    r"(?i)[?&](?:api[_-]?key|access[_-]?token|auth|password|token|key|sig(?:n|nature)?|x-amz-signature|secret)="
    r"([^&\s#\"'<>]+)"
)
_US_PHONE = re.compile(r"(?<!\d)\+1[ -]?\(?[2-9]\d{2}\)?[ -]?\d{3}[ -]?\d{4}(?!\d)")
_CONTEXT_IP = re.compile(r"(?i)\b(?:version|ver|版本)[ :=v]*$")
_CJK_SECRET = re.compile(r"""(?:密码|口令|密钥|令牌)[ \t]*(?:是|为|[:=：＝])[ \t]*([^\s，。；：、,;'"“”‘’]+)""")
_FIELD_QUOTES = frozenset({'"', "'", "“", "‘"})
PERSONAL_TYPES = frozenset({"EMAIL", "IP", "PHONE", "ID_CARD", "BANK_CARD", "NAME", "ADDRESS"})


@dataclass(frozen=True, slots=True)
class SensitiveSpan:
    """原文中的半开区间，不保存原文和占位符。"""

    start: int
    end: int
    kind: str


def _assignment_span(match: re.Match[str]) -> SensitiveSpan | None:
    value = match["value"]
    prefix = match["prefix"]
    start, end = match.span("value")
    text = match.string
    if _is_pagination_cursor_assignment(prefix):
        return None
    if prefix[-1:] in _FIELD_QUOTES:
        quoted = _QUOTED_VALUE.match(text, start - 1)
        if quoted:
            end = quoted.end() - 1
    elif _is_prose_like_assignment(prefix, value):
        return None
    elif "&" in value and re.search(r"[?&][\w.-]+=$", text[max(0, start - 96) : start]):
        end = start + value.index("&")
    if end <= start:
        return None
    return SensitiveSpan(start, end, kind_for_field(prefix))


def _detect_candidates(text: str) -> Iterator[SensitiveSpan]:
    """所有规则只读同一份原文，渲染阶段不再次扫描占位符。"""
    if "PRIVATE KEY" in text:
        for m in PRIVATE_KEY_RE.finditer(text):
            yield SensitiveSpan(*m.span(), "private_key")
    if "ssh-" in text:
        for m in SSH_KEY_RE.finditer(text):
            yield SensitiveSpan(*m.span(), "ssh_key")
    if ":" in text:
        for m in HEADER_SECRET_RE.finditer(text):
            value = m["value"].rstrip()
            if value:
                yield SensitiveSpan(m.start("value"), m.start("value") + len(value), kind_for_field(m["name"]))
    hosts = set()
    if "://" in text and "@" in text:
        for m in URL_CREDENTIALS_RE.finditer(text):
            if ":" in m["userinfo"]:
                hosts.add(m.end())
                yield SensitiveSpan(m.start("userinfo"), m.end(), "url_credentials")
    if "?" in text or "&" in text:
        for m in _QUERY_SECRET.finditer(text):
            yield SensitiveSpan(*m.span(1), "secret")
    if ('"' in text or "'" in text) and (":" in text or "=" in text):
        for m in _QUOTED_ASSIGNMENT.finditer(text):
            if is_sensitive_field_name(m["field"]):
                group = next(key for key in ("double", "single", "number") if m[key] is not None)
                if m[group]:
                    yield SensitiveSpan(*m.span(group), kind_for_field(m["field"]))
    for m in ASSIGNMENT_SECRET_RE.finditer(text):
        span = _assignment_span(m)
        if span:
            yield span
    for m in _CJK_SECRET.finditer(text):
        yield SensitiveSpan(*m.span(1), kind_for_field(m[0][:2]))
    for m in AUTH_SCHEME_SECRET_RE.finditer(text):
        if m["prefix"].lower().startswith("basic"):
            if m["value"].isalpha():
                continue
            kind = "basic_credential"
        else:
            kind = "bearer_token"
        yield SensitiveSpan(*m.span("value"), kind)
    if "eyJ" in text:
        for m in JWT_RE.finditer(text):
            yield SensitiveSpan(*m.span(), "jwt")
    for m in COMMON_SECRET_RE.finditer(text):
        yield SensitiveSpan(*m.span(), "secret")
    if "://" in text and "https://" in text.lower():
        for m in WEBHOOK_URL_RE.finditer(text):
            yield SensitiveSpan(*m.span(), "webhook_url")
    if "-" in text:
        for m in CLI_SECRET_RE.finditer(text):
            yield SensitiveSpan(*m.span("value"), "credential")
    if "@" in text:
        for m in EMAIL_RE.finditer(text):
            if m["address"] and m[0].index("@") + m.start() + 1 not in hosts:
                yield SensitiveSpan(*m.span(), "email")
    for m in _CONTACT_NAME.finditer(text):
        yield SensitiveSpan(*m.span(1), "name")
    if "址" in text or "居住地" in text:
        for m in _ADDRESS.finditer(text):
            if re.search(r"[街道路村巷镇乡]", m[1]) and re.search(r"[0-9一二三四五六七八九十百零〇]+号", m[1]):
                yield SensitiveSpan(*m.span(1), "address")
    # 号码类规则至少包含连续四位数字或数字间的分组符，先排除普通文本。
    if re.search(r"\d{4}|\d[ -]\d", text):
        if "码" in text or "一次性密码" in text or re.search(r"(?i)otp|verification", text):
            for m in _ONE_TIME_CODE.finditer(text):
                yield SensitiveSpan(*m.span(1), "otp")
        for m in PHONE_RE.finditer(text):
            yield SensitiveSpan(*m.span(), "phone")
        if "+1" in text:
            for m in _US_PHONE.finditer(text):
                yield SensitiveSpan(*m.span(), "phone")
        for m in ID_CARD_RE.finditer(text):
            yield SensitiveSpan(*m.span(), "id_card")
        for m in _GROUPED_ID.finditer(text):
            if ID_CARD_RE.fullmatch(m[0].replace(" ", "").replace("-", "")):
                yield SensitiveSpan(*m.span(), "id_card")
        for m in BANK_CARD_CANDIDATE_RE.finditer(text):
            digits = m[0].replace(" ", "").replace("-", "")
            if _luhn_valid(digits):
                yield SensitiveSpan(*m.span(), "bank_card")
    for pattern, marker in ((IPV4_RE, "."), (IPV6_CANDIDATE_RE, ":")):
        if marker not in text or (pattern is IPV4_RE and not re.search(r"\d\.", text)):
            continue
        for m in pattern.finditer(text):
            if m.start() in hosts:
                continue
            if pattern is IPV4_RE and _CONTEXT_IP.search(text[max(0, m.start() - 20) : m.start()]):
                continue
            try:
                ipaddress.ip_address(m[0])
            except ValueError:
                continue
            yield SensitiveSpan(*m.span(), "ip")


def detect_spans(text: str) -> tuple[SensitiveSpan, ...]:
    """按起点排序并合并交叉区域，凭据优先，保护重叠区间的全部字符。"""
    spans = []
    for candidate in sorted(_detect_candidates(text), key=lambda s: (s.start, -s.end)):
        if spans and candidate.start < spans[-1].end:
            prev = spans[-1]
            kind = prev.kind
            if kind.upper() in PERSONAL_TYPES and candidate.kind.upper() not in PERSONAL_TYPES:
                kind = candidate.kind
            spans[-1] = SensitiveSpan(prev.start, max(prev.end, candidate.end), kind)
        else:
            spans.append(candidate)
    return tuple(spans)
