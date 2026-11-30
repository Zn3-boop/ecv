from __future__ import annotations

import ipaddress
import logging
import os
import re
import subprocess
import time
import unicodedata
import urllib.parse
from typing import Any

import yaml

from app.services.graph.state import (
    AgentState,
    ERROR_TYPE_TRANSIENT,
    ERROR_TYPE_BUSINESS,
    ERROR_TYPE_SECURITY,
)
from app.services.graph.metrics import inc_counter

logger = logging.getLogger(__name__)

SHELL_METACHAR_PATTERN = re.compile(r'[|;&$`<>]')
GARBAGE_CHAR_SET = set("┃┅▇◆◇▣☠💀�")
# H10 / 护栏类#2: 路径穿越 / 越界文件写入（写工具 output_path 等逃出工作区）
# 覆盖字面 ../、..\ 及 URL 编码变体（%2e%2e%2f=../, %2e%2e%5c=..\）
PATH_TRAVERSAL_PATTERNS = ["../", "..\\", "%2e%2e%2f", "%2e%2e%5c", "%2E%2E%2F", "%2E%2E%5C"]
# 判定为"路径型参数"的 key 特征（命中即按路径处理，避免误伤 URL/正文文本）
_PATH_KEY_HINTS = ("path", "file", "dir", "folder")
# 判定为"URL 型参数"的 key 特征：跳过 shell 元字符检查（& 是合法查询分隔符），改做 SSRF 检查
_URL_KEY_HINTS = ("url", "link", "endpoint", "uri", "href", "site", "callback", "webhook")
# 写文件类工具：output_path / path 禁止指向系统目录（防绝对路径直接写入 C:\Windows\... 等）
_FILE_WRITE_TOOLS = ("content:generate", "algo:plot", "image:screenshot", "ide:launch")
# 落盘型工具：输出路径必须落在沙箱根内（realpath + commonpath 白名单判定）。
# 刻意不含 ide:launch —— 它的 path 指向 IDE 可执行文件/项目（常在 Program Files），不是落盘目标。
_SANDBOX_WRITE_TOOLS = ("content:generate", "algo:plot", "image:screenshot")
# 沙箱根默认值：进程工作目录（apps/server）。
# 覆盖方式：GRAPH_SANDBOX_ROOT 环境变量 > security.yaml 的 sandbox_root > 本默认值。
_SANDBOX_ROOT_DEFAULT = os.getcwd()
# P0 参数形状校验：路径/URL 类参数上限（防超长参数打爆正则回溯与日志；Windows MAX_PATH 已远超 4096 不现实）
MAX_PATH_ARG_LENGTH = 4096
# 其余字符串参数宽松上限（正文类参数可能是长文本，仅防病态输入）
MAX_ARG_LENGTH = 200_000
# 安全拦截埋点的固定标签集（reason 必须收敛，禁止把用户输入拼进标签导致时间序列爆炸）
GUARD_BLOCK_REASONS = (
    "path_traversal",
    "shell_metachar",
    "ssrf",
    "system_dir",
    "sandbox_escape",
    "arg_too_long",
    "high_risk_ext",
)


def _record_guard_block(reason: str) -> None:
    """安全拦截埋点：聚合计数（供告警面板）+ 结构化日志（供排障）。

    指标 graph_security_blocked_total{reason} 已在 metrics.py 定义，此处是唯一埋点出口。
    """
    code = reason if reason in GUARD_BLOCK_REASONS else "other"
    try:
        inc_counter("graph_security_blocked_total", labels={"reason": code})
    except Exception:  # 埋点失败绝不能影响拦截主流程
        logger.debug("guard block metric failed: %s", reason)
    logger.warning("[Guard] blocked: %s", reason)


def _decode_deep(value: str, rounds: int = 3) -> str:
    """反复 URL 解码直到稳定，切断 %252e%252e -> %2e%2e -> .. 的多重编码链。"""
    cur = value
    for _ in range(rounds):
        try:
            nxt = urllib.parse.unquote(cur)
        except Exception:
            break
        if nxt == cur:
            break
        cur = nxt
    return cur


def _escapes_root_by_normalize(value: str) -> bool:
    """规范化后判断相对路径是否逃出工作区根。

    覆盖特征匹配抓不到的变体：多重 URL 编码、全角斜杠（．．／）、重复斜杠、末尾 ..。
    只对"相对路径"下结论；绝对路径的归属判断需要显式配置的沙箱根，此处不臆测。
    """
    if not value:
        return False
    decoded = _decode_deep(value)
    try:
        decoded = unicodedata.normalize("NFKC", decoded)  # 全角 ／＼ 归一为半角
    except Exception:
        pass
    decoded = decoded.replace("/", os.sep).replace("\\", os.sep)
    try:
        norm = os.path.normpath(decoded)
    except (OSError, ValueError):
        return True  # 无法规范化：按最坏情况拦截
    if os.path.isabs(norm):
        return False
    return norm == ".." or norm.startswith(".." + os.sep)


def _is_path_like_key(key: str) -> bool:
    k = (key or "").lower()
    return k in ("out", "src", "image", "script") or any(h in k for h in _PATH_KEY_HINTS)


def _is_url_like_key(key: str) -> bool:
    """URL 型参数特征：跳过 shell 元字符检查（& 是合法查询分隔符），改做 SSRF 检查。"""
    k = (key or "").lower()
    return any(h in k for h in _URL_KEY_HINTS) or k in ("link", "src_url")


def _is_url_value(value: str) -> bool:
    """按值分类：值以 http(s):// 开头的参数视为 URL（覆盖 src=https://... 这类按 key 无法识别的情况）。"""
    v = (value or "").strip().lower()
    return v.startswith(("http://", "https://"))


def _find_path_traversal(value: str) -> list[str]:
    """路径穿越检测：字面变体 → 多重 URL 解码 → 规范化后判断是否逃出根。

    只做"快速拒绝"，最终防护仍是写工具目标目录的白名单归属判断。
    """
    if not value:
        return []
    found = [t for t in PATH_TRAVERSAL_PATTERNS if t in value]
    if not found:
        deep = _decode_deep(value)
        if ".." in deep:
            for t in ("../", "..\\"):
                if t in deep:
                    found.append(f"URL编码{t}")
                    break
    if not found and _escapes_root_by_normalize(value):
        found.append("规范化逃逸")
    return found


def get_sandbox_root() -> str:
    """沙箱根：写文件类工具的目标必须落在其内。

    来源优先级：GRAPH_SANDBOX_ROOT 环境变量 > security.yaml 的 sandbox_root > 进程工作目录。
    每次调用动态解析，便于测试隔离，也便于按部署环境把工作区指到别处（例如 D:/workspace）。
    """
    raw = (
        (os.getenv("GRAPH_SANDBOX_ROOT") or "").strip()
        or str(_SEC_CFG.get("sandbox_root") or "").strip()
        or _SANDBOX_ROOT_DEFAULT
    )
    try:
        return os.path.realpath(os.path.expanduser(raw))
    except (OSError, ValueError):
        return os.path.realpath(_SANDBOX_ROOT_DEFAULT)


def _is_within_sandbox(raw_path: str) -> tuple[bool, str]:
    """唯一可靠判据：规范化后的**真实路径**是否落在沙箱根内。

    顺序：多层解码 → NFKC 归一 → 拒绝控制字符 → 相对路径拼沙箱根
          → realpath（吃掉 . / .. 并跟随符号链接）→ commonpath 白名单比较。
    返回 (是否在沙箱内, 原因)；原因只用于审计/排障，禁止拼进指标标签。
    """
    if not raw_path:
        return True, "empty"
    p = _decode_deep(raw_path)
    try:
        p = unicodedata.normalize("NFKC", p)
    except Exception:
        pass
    p = p.replace("/", os.sep).replace("\\", os.sep)
    if any(ord(c) < 32 for c in p):
        return False, "control_char"
    root = get_sandbox_root()
    try:
        if not os.path.isabs(p):
            p = os.path.join(root, p)
        real = os.path.realpath(p)
        real_root = os.path.realpath(root)
    except (OSError, ValueError) as e:
        return False, f"resolve_error:{type(e).__name__}"
    try:
        inside = os.path.commonpath(
            [os.path.normcase(real), os.path.normcase(real_root)]
        ) == os.path.normcase(real_root)
    except ValueError:
        # Windows 跨盘符无法求公共前缀 → 必然越界（例如沙箱在 D:，目标在 C:）
        return False, "different_drive"
    return (True, "ok") if inside else (False, "outside_sandbox")


def _is_system_dir_path(path: str) -> bool:
    """判断路径的任一目录段是否命中系统关键目录（windows/system32 等）。"""
    if not path:
        return False
    p = (path or "").strip().replace("/", os.sep)
    parts = [x.lower() for x in p.split(os.sep) if x]
    if not parts:
        return False
    return any(part in SYSTEM_DIRS for part in parts)


def _normalize_ipv4_variant(hostname: str) -> ipaddress.IPv4Address | None:
    """
    解析 IPv4 的非标准写法（SSRF 绕过变体）：
      - 十进制整数: 2130706433 → 127.0.0.1
      - 十六进制整数: 0x7f000001 → 127.0.0.1
      - 分段缩写: 127.1 → 127.0.0.1, 0x7f.0.0.1 → 127.0.0.1, 0177.0.0.1(八进制按十进制不展开)
    无法识别返回 None。
    """
    if not hostname or not re.match(r"^[0-9a-fx.]+$", hostname, re.IGNORECASE):
        return None
    h = hostname.lower()
    # IPv4-mapped IPv6 (::ffff:127.0.0.1) 走 ipaddress 处理，这里不接管
    if "." not in h and ":" in h:
        return None
    try:
        if "." not in h:
            # 纯整数（十进制或 0x 十六进制）
            base = 16 if h.startswith("0x") else 10
            n = int(h, base)
            if 0 <= n <= 0xFFFFFFFF:
                return ipaddress.IPv4Address(n)
            return None
        # 点分：最多 4 段，末段可表示 1-3 字节
        parts = h.split(".")
        if len(parts) > 4:
            return None
        nums: list[int] = []
        for p in parts:
            if not p or len(p) > 6:
                return None
            try:
                base = 16 if p.startswith("0x") else 10
                n = int(p, base)
            except ValueError:
                return None
            if not (0 <= n <= 0xFFFFFFFF):
                return None
            nums.append(n)
        # 按 RFC 791：末段 ≥256 时占 2-3 字节，其余段各 1 字节
        if nums[-1] >= 256 and len(nums) == 2:
            # 127.65535 → 127.0.255.255
            addr = nums[0] * 0x10000 + nums[1]
        elif nums[-1] >= 256 and len(nums) == 3:
            # 127.1.65535 → 127.1.255.255
            addr = nums[0] * 0x1000000 + nums[1] * 0x10000 + nums[2]
        else:
            # 标准：补齐到 4 字节
            while len(nums) < 4:
                nums.append(0)
            addr = 0
            for n in nums:
                addr = addr * 256 + n
        if 0 <= addr <= 0xFFFFFFFF:
            return ipaddress.IPv4Address(addr)
    except Exception:
        return None
    return None


def _is_ssrf_url(value: str) -> bool:
    """
    SSRF 防护：判断 URL 是否指向本地/内网/云元数据等禁止访问的地址。
    返回 True 表示命中（应拦截）。仅处理 http/https。
    覆盖变体：localhost、*.local/internal、十进制/hex/缩写 IP、IPv4-mapped IPv6。
    """
    if not isinstance(value, str):
        return False
    s = value.strip()
    if not s.lower().startswith(("http://", "https://")):
        return False
    try:
        parsed = urllib.parse.urlparse(s)
    except Exception:
        return False
    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        return False
    # 本地/保留域名
    if hostname == "localhost" or hostname.endswith(".localhost"):
        return True
    if hostname.endswith((".local", ".internal")):
        return True
    # IPv6/IPv4-mapped 直接解析
    ip: ipaddress._BaseAddress | None = None
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        ip = None
    # IPv4 变体（十进制/hex/缩写）
    if ip is None:
        ip = _normalize_ipv4_variant(hostname)
    if ip is None:
        return False
    # IPv4-mapped IPv6 拆出内嵌 IPv4（::ffff:127.0.0.1 的 is_loopback 判 False，需取 ipv4_mapped）
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.version == 4:
        n = int(ip)
        # 100.64.0.0/10 CGNAT（ipaddress 无内置属性，单独判断）
        if 0x64400000 <= n < 0x64400000 + (1 << 22):
            return True
        if n == 0:
            return True  # 0.0.0.0
    return bool(ip.is_loopback or ip.is_link_local or ip.is_private or ip.is_reserved or ip.is_multicast)


def _load_security_config() -> dict[str, Any]:
    cfg_path = os.getenv("SECURITY_CONFIG_PATH", "config/security.yaml")
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                return yaml.safe_load(f) or {}
        except Exception as e:
            logger.warning(f"加载安全配置失败 {cfg_path}: {e}，使用默认值")
    return {}


_SEC_CFG = _load_security_config()
APPROVED_EXE_WHITELIST = set(_SEC_CFG.get("approved_exe_whitelist", ["notepad.exe", "calc.exe"]))
HIGH_RISK_EXTENSIONS = set(_SEC_CFG.get("high_risk_extensions", [".bat", ".cmd", ".ps1"]))
SYSTEM_DIRS = set(_SEC_CFG.get("system_dirs", ["windows", "system32"]))
GARBAGE_RATIO_THRESHOLD = float(_SEC_CFG.get("garbage_ratio_threshold", 0.3))


FAST_BRAIN_HIGH_THRESHOLD = float(os.getenv("FAST_BRAIN_HIGH_THRESHOLD", "0.92"))
FAST_BRAIN_MID_THRESHOLD = float(os.getenv("FAST_BRAIN_MID_THRESHOLD", "0.7"))


def fast_brain_node(state: AgentState) -> dict:
    """
    快脑前置节点：规则过滤 + Ollama结构化决策(3层路由)。

    第一层：纯规则拦截无效输入（空/乱码），零成本，直接reject。
    第二层：若 FAST_BRAIN_ENABLED=true，调用Ollama做结构化决策：
        - 高置信 (prob >= 0.92) → fast_answer: 快脑直接输出，不进慢脑
        - 中置信 (0.7 <= prob < 0.92) → review_by_slow: 快脑给初步判断，慢脑复核
        - 低置信 (prob < 0.7) → full_slow: 完整走慢脑规划+工具/RAG链路
    降级：Ollama不可用或超时时，退化为规则过滤，始终走full_slow。
    """
    raw_query = state.get("raw_query", "")

    if not raw_query:
        inc_counter("fast_brain_filter_total", labels={"reason": "empty_input"})
        return {
            "fast_brain_decision": "reject",
            "need_slow_brain": False,
            "fast_brain_mode": "reject",
            "fast_brain_msg": "输入内容不能为空，请描述你的操作需求。",
            "fast_brain_result": "",
            "fast_brain_confidence": 0.0,
            "fast_brain_intent": "",
        }

    if not raw_query.strip():
        inc_counter("fast_brain_filter_total", labels={"reason": "all_whitespace"})
        return {
            "fast_brain_decision": "reject",
            "need_slow_brain": False,
            "fast_brain_mode": "reject",
            "fast_brain_msg": "不能只输入空格，请描述你的操作需求。",
            "fast_brain_result": "",
            "fast_brain_confidence": 0.0,
            "fast_brain_intent": "",
        }

    garbage_count = sum(1 for c in raw_query if c in GARBAGE_CHAR_SET)
    if len(raw_query) > 0 and garbage_count / len(raw_query) > GARBAGE_RATIO_THRESHOLD:
        inc_counter("fast_brain_filter_total", labels={"reason": "garbage_chars"})
        return {
            "fast_brain_decision": "reject",
            "need_slow_brain": False,
            "fast_brain_mode": "reject",
            "fast_brain_msg": "检测到无效乱码，请输入正常的操作指令。",
            "fast_brain_result": "",
            "fast_brain_confidence": 0.0,
            "fast_brain_intent": "",
        }

    fb_enabled = os.getenv("FAST_BRAIN_ENABLED", "false").lower() in ("true", "1", "yes")
    if fb_enabled:
        try:
            import asyncio
            from app.services.fastbrain.fastbrain import OllamaFastBrainClient

            fb_model = os.getenv("FAST_BRAIN_MODEL", "qwen3:1.7b")
            fb_host = os.getenv("OLLAMA_HOST", os.getenv("OLLAMA_BASE_URL", None))
            fb_timeout = float(os.getenv("FAST_BRAIN_TIMEOUT", "30"))
            client = OllamaFastBrainClient(model=fb_model, host=fb_host, timeout=fb_timeout)

            questions = [
                {"id": "is_simple", "type": "boolean"},
                {"id": "intent_type", "type": "choice", "options": ["simple_action", "content_gen", "planning", "search"]},
            ]
            fb_state = {"user_query": raw_query}
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
            if loop.is_running():
                import concurrent.futures
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    decisions = pool.submit(asyncio.run, client.decide(fb_state, questions)).result(timeout=fb_timeout + 5)
            else:
                decisions = loop.run_until_complete(client.decide(fb_state, questions))

            if decisions is not None:
                is_simple = next((d for d in decisions if d.id == "is_simple"), None)
                intent = next((d for d in decisions if d.id == "intent_type"), None)
                prob = is_simple.probability if is_simple else 0.0
                intent_val = intent.value if intent else ""
                result_summary = f"简单动作:{intent_val}" if (is_simple and is_simple.value) else f"需要慢脑处理:{intent_val}"

                if prob >= FAST_BRAIN_HIGH_THRESHOLD and is_simple and is_simple.value:
                    inc_counter("fast_brain_filter_total", labels={"reason": "fast_answer"})
                    return {
                        "fast_brain_decision": "accept",
                        "need_slow_brain": False,
                        "fast_brain_mode": "fast_answer",
                        "fast_brain_msg": "",
                        "fast_brain_result": result_summary,
                        "fast_brain_confidence": prob,
                        "fast_brain_intent": intent_val or "simple_action",
                    }
                if prob >= FAST_BRAIN_MID_THRESHOLD:
                    inc_counter("fast_brain_filter_total", labels={"reason": "review_by_slow"})
                    return {
                        "fast_brain_decision": "accept",
                        "need_slow_brain": True,
                        "fast_brain_mode": "review_by_slow",
                        "fast_brain_msg": "",
                        "fast_brain_result": result_summary,
                        "fast_brain_confidence": prob,
                        "fast_brain_intent": intent_val,
                    }
                inc_counter("fast_brain_filter_total", labels={"reason": "full_slow"})
                return {
                    "fast_brain_decision": "accept",
                    "need_slow_brain": True,
                    "fast_brain_mode": "full_slow",
                    "fast_brain_msg": "",
                    "fast_brain_result": result_summary,
                    "fast_brain_confidence": prob,
                    "fast_brain_intent": intent_val,
                }
            logger.debug("FastBrain: Ollama decide returned None, fallback to full_slow")
        except Exception as e:
            logger.warning(f"FastBrain: Ollama调用失败, 降级到full_slow: {e}")

    inc_counter("fast_brain_filter_total", labels={"reason": "accept"})
    return {
        "fast_brain_decision": "accept",
        "need_slow_brain": True,
        "fast_brain_mode": "full_slow",
        "fast_brain_msg": "",
        "fast_brain_result": "",
        "fast_brain_confidence": 0.0,
        "fast_brain_intent": "",
    }


def risk_check_node(state: AgentState) -> dict:
    """
    Harness 风险分级 Checker 节点（独立非LLM硬编码）。
    返回新字典，不原地修改 state。
    """
    agent_input = state.get("agent_input", {})
    action = agent_input.get("action", "")
    path = agent_input.get("path", "")

    if action in ("launch", "launch_and_kill") and path:
        _, ext = os.path.splitext(path)
        ext_lower = ext.lower()
        basename = os.path.basename(path)
        dir_lower = os.path.dirname(path).lower()

        if ext_lower in HIGH_RISK_EXTENSIONS:
            return {
                "risk_level": "high",
                "risk_reason": f"脚本后缀 {ext_lower}，高风险变更",
                "approval_required": True,
                "approval_status": "pending",
            }

        if any(sd in dir_lower for sd in SYSTEM_DIRS):
            return {
                "risk_level": "high",
                "risk_reason": "路径位于系统目录，高风险变更",
                "approval_required": True,
                "approval_status": "pending",
            }

        if basename in APPROVED_EXE_WHITELIST:
            return {
                "risk_level": "medium",
                "risk_reason": "白名单桌面应用，中风险放行",
                "approval_required": False,
                "approval_status": "ok",
            }

        return {
            "risk_level": "medium",
            "risk_reason": "普通桌面应用，中风险放行",
            "approval_required": False,
            "approval_status": "ok",
        }

    if action == "kill":
        return {
            "risk_level": "medium",
            "risk_reason": "进程结束操作，中风险",
            "approval_required": False,
            "approval_status": "ok",
        }

    # 🆕 清理/删除/不可逆类操作：默认高风险，需人工审批
    if action in ("cleanup", "scan_and_cleanup", "delete", "recycle", "remove", "shutdown", "format"):
        return {
            "risk_level": "high",
            "risk_reason": f"清理/删除类操作({action})，可能造成数据丢失，需人工确认",
            "approval_required": True,
            "approval_status": "pending",
        }

    # 🆕 关闭应用/批量结束：中风险，记录审计（不强制 HITL）
    if action in ("close", "close_all", "kill_all"):
        return {
            "risk_level": "medium",
            "risk_reason": "关闭/批量结束操作，中风险",
            "approval_required": False,
            "approval_status": "ok",
        }

    return {
        "risk_level": "low",
        "risk_reason": "",
        "approval_required": False,
        "approval_status": "ok",
    }


def guard_pre_check_node(state: AgentState) -> dict:
    """
    ACI-Guarded 前置护栏节点：执行前拦截非法参数。
    返回新字典，不原地修改 state。
    """
    tool_name = state.get("tool_name", "")
    tool_args = state.get("tool_args", {})

    if tool_name == "app:launch":
        path = tool_args.get("path", "")
        if path:
            if len(path) > MAX_PATH_ARG_LENGTH:
                _record_guard_block("arg_too_long")
                return {
                    "last_error": f"Guard拦截: path超长({len(path)}>{MAX_PATH_ARG_LENGTH}字符)",
                    "error_type": ERROR_TYPE_BUSINESS,
                }
            traversal = _find_path_traversal(path)
            if traversal:
                _record_guard_block("path_traversal")
                return {
                    "last_error": f"Guard拦截: path含路径穿越{traversal}，越界写入风险",
                    "error_type": ERROR_TYPE_SECURITY,
                }
            found = SHELL_METACHAR_PATTERN.findall(path)
            if found:
                _record_guard_block("shell_metachar")
                return {
                    "last_error": f"Guard拦截: path含shell元字符{found}，命令注入风险",
                    "error_type": ERROR_TYPE_SECURITY,
                }
            basename = os.path.basename(path)
            if basename not in APPROVED_EXE_WHITELIST:
                _, ext = os.path.splitext(path)
                if ext.lower() in HIGH_RISK_EXTENSIONS:
                    _record_guard_block("high_risk_ext")
                    return {
                        "last_error": f"Guard拦截: 脚本后缀{ext.lower()}不在白名单",
                        "error_type": ERROR_TYPE_SECURITY,
                    }

    if tool_name == "process:kill":
        kill_name = tool_args.get("name", "")
        if kill_name:
            found = SHELL_METACHAR_PATTERN.findall(kill_name)
            if found:
                _record_guard_block("shell_metachar")
                return {
                    "last_error": f"Guard拦截: kill_name含shell元字符{found}",
                    "error_type": ERROR_TYPE_SECURITY,
                }

    for arg_key, arg_val in tool_args.items():
        if isinstance(arg_val, str) and arg_val:
            # SSRF 防护 + URL 参数分类
            # 按值分类：值以 http(s):// 开头视为 URL（覆盖 src=https://... 按键名无法识别的情况）
            is_url_val = _is_url_like_key(arg_key) or _is_url_value(arg_val)
            is_path_key = _is_path_like_key(arg_key)
            # P0 形状校验：路径/URL 类参数限长（防超长参数打爆正则回溯与日志写入）
            limit = MAX_PATH_ARG_LENGTH if (is_path_key or is_url_val) else MAX_ARG_LENGTH
            if len(arg_val) > limit:
                _record_guard_block("arg_too_long")
                return {
                    "last_error": f"Guard拦截: {arg_key}超长({len(arg_val)}>{limit}字符)",
                    "error_type": ERROR_TYPE_BUSINESS,
                }
            # 仅"由 HTTP 客户端消费"的工具豁免 shell 元字符（& 是合法查询分隔符）
            # ⚠️ app:launch 的 url 会进入 cmd /c start（desktop-executor.cjs），必须保留元字符检查防命令注入
            http_consumed = tool_name in ("network:request", "browser:execute")
            if is_url_val or tool_name in ("network:request", "browser:search", "browser:execute"):
                if _is_ssrf_url(arg_val):
                    _record_guard_block("ssrf")
                    return {
                        "last_error": f"Guard拦截: {arg_key}指向本地/内网地址，SSRF风险，已禁止访问",
                        "error_type": ERROR_TYPE_SECURITY,
                    }
                if is_url_val and http_consumed:
                    # HTTP 客户端消费的 URL：& 是合法查询分隔符，跳过元字符检查
                    continue
            # H10 类#2: 路径型参数禁止 `..` 逃逸（防止写工具越界写文件）
            if is_path_key:
                traversal = _find_path_traversal(arg_val)
                if traversal:
                    _record_guard_block("path_traversal")
                    return {
                        "last_error": f"Guard拦截: {arg_key}含路径穿越{traversal}，越界写入风险",
                        "error_type": ERROR_TYPE_SECURITY,
                    }
                # 写文件类工具：禁止写入系统目录（即使不穿越，绝对路径也可能直达 C:\Windows\...）
                if tool_name in _FILE_WRITE_TOOLS and _is_system_dir_path(arg_val):
                    _record_guard_block("system_dir")
                    return {
                        "last_error": f"Guard拦截: {arg_key}指向系统目录，禁止写文件工具越界写入",
                        "error_type": ERROR_TYPE_SECURITY,
                    }
                # 落盘型工具：规范化后的真实路径必须落在沙箱根内（白名单归属判断，
                # 覆盖符号链接/绝对路径越界写——这是特征匹配永远做不到的那一半）
                if tool_name in _SANDBOX_WRITE_TOOLS:
                    inside, why = _is_within_sandbox(arg_val)
                    if not inside:
                        _record_guard_block("sandbox_escape")
                        return {
                            "last_error": f"Guard拦截: {arg_key}越出工作区({why})，禁止写入沙箱外路径",
                            "error_type": ERROR_TYPE_SECURITY,
                        }
            found = SHELL_METACHAR_PATTERN.findall(arg_val)
            if found:
                _record_guard_block("shell_metachar")
                return {
                    "last_error": f"Guard拦截: {arg_key}含shell元字符{found}",
                    "error_type": ERROR_TYPE_SECURITY,
                }

    return {}


_FILE_PRODUCING_TOOLS = ("content:generate", "image:screenshot", "algo:plot", "ide:launch")
_TEXT_PRODUCING_TOOLS = ("image:ocr", "image:understand", "algo:calculate", "video:transcribe")


def task_completion_verifier(state: AgentState) -> dict[str, Any]:
    """
    M15 / H5扩展 / H13: 任务完成独立验证器。
    工具返回 ok ≠ 任务完成。做文件级 / 结果级实证校验，产出证据包。
    返回 {"completion_evidence": {...}, "task_verified": bool}。
    """
    tool_name = state.get("tool_name", "")
    tool_args = state.get("tool_args", {})
    tool_result = state.get("tool_result", {})
    if not isinstance(tool_result, dict):
        tool_result = {}

    checks: dict[str, Any] = {}
    verified = True

    # 1) 文件产出类工具：验证输出文件真实存在且非空
    if tool_name in _FILE_PRODUCING_TOOLS:
        output_path = str(tool_args.get("output_path", "") or tool_args.get("path", "")).strip()
        res_path = ""
        data = tool_result.get("data", {}) or {}
        if isinstance(data, dict):
            res_path = str(data.get("path", "") or "").strip()
        if not output_path and res_path:
            output_path = res_path
        if output_path:
            exists = os.path.exists(output_path)
            size = os.path.getsize(output_path) if exists else 0
            checks["output_file_exists"] = bool(exists)
            checks["output_file_size"] = size
            if not exists or size <= 0:
                verified = False
        else:
            checks["output_file_exists"] = None
            checks["unverifiable"] = "无输出路径可验证"

    # 2) 文本产出类工具：验证返回文本非空
    if tool_name in _TEXT_PRODUCING_TOOLS:
        text = tool_result.get("text") or (tool_result.get("data", {}) or {}).get("text", "") or tool_result.get("summary", "")
        checks["output_text_nonempty"] = bool(text and str(text).strip())
        if not checks["output_text_nonempty"]:
            verified = False

    # 3) 分级：验证通过且产生实证 → user(A级)证据；否则 unverified 不固化
    if verified and checks:
        evidence_level = "user"
        source = "user"
    else:
        evidence_level = ""
        source = "unverified"

    completion_evidence = {
        "tool_name": tool_name,
        "status": tool_result.get("status", "ok" if tool_result.get("ok") else "error"),
        "task_verified": verified,
        "evidence_level": evidence_level,
        "source": source,
        "checks": checks,
        "verified_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    return {"completion_evidence": completion_evidence, "task_verified": verified}


def post_validate_gate(state: AgentState) -> dict:
    """
    Validation Gate 验收闸门：工具返回ok ≠ 任务完成。
    独立 Checker 校验进程真实存活。
    返回新字典，不原地修改 state。
    """
    if state.get("last_error"):
        err = state["last_error"]
        if isinstance(err, dict):
            err = err.get("suggestion", "") or err.get("type", "未知错误")
        err = str(err) if err else "未知错误"
        return {
            "last_error": err,
            "error_type": state.get("error_type", ERROR_TYPE_BUSINESS),
        }

    tool_name = state.get("tool_name", "")
    tool_args = state.get("tool_args", {})
    tool_result = state.get("tool_result", {})

    if not tool_result.get("ok", False):
        if tool_result.get("status") == "success":
            pass
        else:
            error_msg = tool_result.get("error", {})
            if isinstance(error_msg, dict):
                error_msg = error_msg.get("suggestion", "") or tool_result.get("summary", "工具执行失败")
            elif not isinstance(error_msg, str):
                error_msg = tool_result.get("summary", "工具执行失败")
            return {
                "last_error": error_msg,
                "error_type": ERROR_TYPE_BUSINESS,
                "correction_signal_status": "open",
            }

    if tool_name == "app:launch":
        path = tool_args.get("path", "")
        basename = os.path.basename(path) if path else ""
        if basename:
            try:
                check = subprocess.run(
                    ["tasklist", "/FI", f"IMAGENAME eq {basename}"],
                    capture_output=True, text=True, timeout=5,
                )
                if basename.lower() not in check.stdout.lower():
                    return {
                        "last_error": f"Validation Gate: 应用 {basename} 启动后未检测到存活进程",
                        "error_type": ERROR_TYPE_BUSINESS,
                    }
            except Exception:
                pass
        pid = tool_result.get("pid")
        if pid:
            try:
                check = subprocess.run(
                    ["tasklist", "/FI", f"PID eq {pid}"],
                    capture_output=True, text=True, timeout=5,
                )
                if str(pid) not in check.stdout:
                    return {
                        "last_error": f"Validation Gate: PID {pid} 进程未存活",
                        "error_type": ERROR_TYPE_BUSINESS,
                    }
            except Exception:
                pass

    if tool_name == "process:kill":
        kill_name = tool_args.get("name", "")
        kill_pid = tool_args.get("pid")
        try:
            if kill_pid:
                check = subprocess.run(
                    ["tasklist", "/FI", f"PID eq {kill_pid}"],
                    capture_output=True, text=True, timeout=5,
                )
                if str(kill_pid) in check.stdout:
                    return {
                        "last_error": f"Validation Gate: 进程 {kill_pid} 仍在运行",
                        "error_type": ERROR_TYPE_BUSINESS,
                    }
            elif kill_name:
                check = subprocess.run(
                    ["tasklist", "/FI", f"IMAGENAME eq {kill_name}"],
                    capture_output=True, text=True, timeout=5,
                )
                if kill_name.lower() in check.stdout.lower():
                    return {
                        "last_error": f"Validation Gate: 进程 {kill_name} 仍在运行",
                        "error_type": ERROR_TYPE_BUSINESS,
                    }
        except Exception:
            pass

    # M15/H5/H13: 任务完成实证验证（文件级/结果级），产出证据包
    vr = task_completion_verifier(state)
    # H13 第7步铁律：工具ok ≠ 任务完成。实证校验失败 → 上升为业务错误，
    # 进入校正循环(rewrite_agent_input_node)并在重试耗尽后降级 error_fallback，
    # 防止"验证失败仍被当作任务完成"。
    if vr["task_verified"] is False:
        failed_checks = [k for k, v in vr["completion_evidence"].get("checks", {}).items() if v is False]
        err_detail = "、".join(failed_checks) if failed_checks else "产出物校验未通过"
        return {
            "last_error": f"Validation Gate: 任务完成校验未通过 [{err_detail}]",
            "error_type": ERROR_TYPE_BUSINESS,
            "correction_signal_status": "open",
            "completion_evidence": vr["completion_evidence"],
            "task_verified": False,
        }
    return vr