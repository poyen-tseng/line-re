"""Hand an owner's LINE command to an OpenBot agent and post the answer back.

Named hand-offs accept `交給 OpenBot <alias>：<question>` and
`幫我問<alias>：<question>` after the bot's @-mention is removed.
Read-only Meet monitoring queries can also be routed to the maintenance agent.

`alias` must be one of the configured names (`targets`); the model and the
LINE text never choose an agent id. Only rooms listed in `rooms` and
messages that pass the group-bot filter (owner + real MENTION metadata)
reach this module.

Flow, all configured in bot_config.json `openbot_dispatch` (gitignored):

1. `request_id` = sha256(room, message id)[:32], so a replayed LINE message
   maps to the same request and is never submitted twice.
2. `<dir>/<request_id>.request.json` = {request_id, target, question} is
   written atomically; the room and chat name stay only in the local
   state file (`state_file`), never in the request.
3. A signed `line.agent.request` event is POSTed to `webhook_url`:
   x-openbot-signature = sha256=HMAC-SHA256(secret, "<ts>.<id>." + body).
   The secret comes from the `secret_env` variable or the first readable
   `secret_files` path; it is never printed, logged or written.
4. `poll()` looks for `<dir>/<request_id>.result.json` = {"text": ...} and
   returns each due reply once ("sending" is persisted before the send, so
   a crash never duplicates it). Requests older than `timeout_s` produce one
   timeout notice.
"""
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import time
import urllib.error
import urllib.request

import line_common as lc
import platform_compat as pc

DEFAULT_TARGETS = ("系統維護", "會議小助手", "LINE控制者", "Word輸出", "LINE傳送")
QUESTION_MAX = 1000
DEFAULT_TIMEOUT = 1800.0
SEND_ATTEMPTS = 3
_PREFIX = re.compile(r"^\s*交給\s*openbot\s*(.*)$", re.I | re.S)
_ALIAS = re.compile(r"^\s*([^\s:：]+)\s*[:：]\s*(.*)$", re.S)
_NAMED_QUESTION = re.compile(
    r"^\s*(?:請\s*)?(?:(?:幫我|替我|代我)\s*)?(?:詢問|問)\s*"
    r"(?:open\s*bot\s*)?([^\s:：]+)(?:\s*[:：]\s*|\s+)(.*)$",
    re.I | re.S,
)
_MEET_REFERENCE = re.compile(r"google\s*meet", re.I)
_MEET_MONITOR_QUERY = re.compile(
    r"(?:(?:請\s*)?(?:幫我\s*)?(?:說明|查(?:一下|詢|看)?|確認|列出|告訴我|問)\s*)?"
    r"(?:你(?:們)?的\s*)?(?:google\s*meet\s*(?:助理(?:系統)?|小助手)?\s*(?:的\s*)?)?"
    r"(?:目前|現在)?\s*(?:所|正在|有在)?\s*(?:監控|監聽|巡檢)(?:的)?\s*"
    r"(?:google\s*meet\s*)?(?:會議(?:室)?\s*)?(?:網址|連結|狀態|設定)"
    r"(?:是什麼|有哪些)?[。！？?!]*",
    re.I,
)
REQUEST_ID = re.compile(r"[0-9a-f]{32}\Z")


class DispatchError(RuntimeError):
    pass


@dataclass
class Parsed:
    target: str = ""
    question: str = ""
    error: str = ""


def parse(command, targets=DEFAULT_TARGETS):
    """None when the command is not a dispatch; else Parsed (maybe with error)."""
    command = (command or "").strip()
    explicit = _PREFIX.match(command)
    if explicit:
        rest = _ALIAS.match(explicit.group(1))
        if not rest:
            return Parsed(error=f"格式：交給 OpenBot <對象>：<問題>。可用對象：{'、'.join(targets)}")
        alias, question = rest.groups()
        if alias not in targets:
            return Parsed(error=f"未知的對象「{alias[:20]}」。可用對象：{'、'.join(targets)}")
    else:
        named = _NAMED_QUESTION.fullmatch(command)
        if named and named.group(1) in targets:
            alias, question = named.groups()
        elif "系統維護" in targets and _MEET_REFERENCE.search(command) and _MEET_MONITOR_QUERY.fullmatch(command):
            alias = "系統維護"
            question = f"{command} 請唯讀查證，只回報適合在原群組分享的資料。"
        else:
            return None
    question = question.strip()
    if not question:
        return Parsed(error="問題是空的")
    if len(question) > QUESTION_MAX:
        return Parsed(error=f"問題超過 {QUESTION_MAX} 字")
    return Parsed(target=alias, question=question)


_CAPABILITY_QUESTION = re.compile(
    r"^(?:請(?:問|說明|告訴我)\s*)?(?:你|openbart)?\s*(?:現在|目前)?\s*"
    r"(?:是否|能|可|有辦法).*?open\s*bot\s*agents?\s*"
    r"(?:相互|互相|直接)?\s*(?:溝通|通訊|協作|聯絡|對話|轉交|詢問)"
    r"(?:嗎|呢)?[？?。！!\s]*$",
    re.I,
)


def capability_reply(command, targets):
    if not targets or not _CAPABILITY_QUESTION.fullmatch(command or ""):
        return None
    return (
        "可以從這個群組聯絡 OpenBot Agent。請用 LINE 的 @ 功能標記我，再輸入"
        f"「幫我問{targets[0]}：<問題>」。"
        + ("也可以直接問「請查 Google Meet 監聽網址」。" if "系統維護" in targets else "")
        + "完成後會在這個群組回覆。"
        f"可指定的對象有 {'、'.join(targets)}。"
    )


def request_id_for(room, message_id):
    return hashlib.sha256(f"line:{room}:{message_id}".encode()).hexdigest()[:32]


def sign(secret, timestamp, delivery_id, body):
    mac = hmac.new(secret.encode("utf-8"), f"{timestamp}.{delivery_id}.".encode() + body,
                   hashlib.sha256)
    return "sha256=" + mac.hexdigest()


class Dispatcher:
    def __init__(self, cfg, base_dir=None):
        if not isinstance(cfg, dict):
            raise DispatchError("openbot_dispatch must be an object")
        base = Path(base_dir or Path(__file__).parent)
        self.rooms = {r for r in cfg.get("rooms", []) if isinstance(r, str) and lc.MID_RE.fullmatch(r)}
        self.targets = tuple(t.strip() for t in cfg.get("targets", DEFAULT_TARGETS) if str(t).strip())
        self.url = cfg.get("webhook_url", "")
        if not re.fullmatch(r"https?://\S+", self.url or ""):
            raise DispatchError("webhook_url missing")
        self.dir = Path(os.path.expanduser(cfg.get("dir", "")))
        if not str(self.dir) or str(self.dir) == ".":
            raise DispatchError("dir missing")
        self.state_path = base / cfg.get("state_file", "openbot_dispatch_state.json")
        self.secret_env = cfg.get("secret_env", "")
        self.secret_files = [os.path.expanduser(p) for p in cfg.get("secret_files", [])]
        self.timeout = float(cfg.get("timeout_s", DEFAULT_TIMEOUT))
        self.http_timeout = float(cfg.get("http_timeout_s", 10))

    # --- state -------------------------------------------------------------
    def _load(self):
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise DispatchError(f"dispatch state unreadable: {exc}") from exc
        return data if isinstance(data, dict) else {}

    def _save(self, rows):
        lc.atomic_write_text(self.state_path, json.dumps(rows, ensure_ascii=False, indent=1) + "\n")

    def _update(self, rid, **changes):
        with pc.locked_path(str(self.state_path) + ".lock"):
            rows = self._load()
            if rid in rows:
                rows[rid].update(changes)
                self._save(rows)

    # --- secret --------------------------------------------------------------
    def _secret(self):
        value = os.environ.get(self.secret_env, "") if self.secret_env else ""
        if not value:
            for path in self.secret_files:
                try:
                    value = Path(path).read_text(encoding="utf-8").strip()
                except OSError:
                    continue
                if value:
                    break
        if not value:
            raise DispatchError("webhook signing secret is not configured")
        return value

    # --- submit ------------------------------------------------------------
    def handles(self, room):
        return room in self.rooms

    def submit(self, room, chat, message_id, parsed, dry_run=False):
        """Return (reply_text, request_id). Never raises for delivery errors."""
        rid = request_id_for(room, message_id)
        if dry_run:
            return f"[dry-run] 會交給 {parsed.target}（{rid[:8]}），不送出", rid
        with pc.locked_path(str(self.state_path) + ".lock"):
            rows = self._load()
            if rid in rows:
                return None, rid  # already submitted: never twice
            self.dir.mkdir(parents=True, exist_ok=True)
            request = {"request_id": rid, "target": parsed.target, "question": parsed.question}
            lc.atomic_write_text(self.dir / f"{rid}.request.json",
                                 json.dumps(request, ensure_ascii=False) + "\n")
            rows[rid] = dict(room=room, chat=chat or "", target=parsed.target,
                             message_id=message_id, created=time.time(),
                             status="submitting", attempts=0)
            self._save(rows)
        try:
            code = self._post(rid, parsed.target, parsed.question)
        except DispatchError as exc:
            self._update(rid, status="failed", detail=str(exc)[:200])
            return f"無法交給 {parsed.target}：{exc}", rid
        self._update(rid, status="pending", http=code)
        return f"已交給 OpenBot {parsed.target}（{rid[:8]}），完成後會在這裡回覆", rid

    def _post(self, rid, target, question):
        body = json.dumps({"type": "line.agent.request",
                           "data": {"request_id": rid, "target": target, "question": question}},
                          ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ts = str(int(time.time()))
        headers = {"Content-Type": "application/json", "x-openbot-timestamp": ts,
                   "x-openbot-delivery-id": rid,
                   "x-openbot-signature": sign(self._secret(), ts, rid, body)}
        req = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.http_timeout) as resp:
                code = resp.status
        except urllib.error.HTTPError as exc:
            raise DispatchError(f"webhook HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise DispatchError(f"webhook 無法連線（{type(exc).__name__}）") from None
        if code not in (200, 202):
            raise DispatchError(f"webhook HTTP {code}")
        return code

    # --- results -------------------------------------------------------------
    def poll(self, now=None):
        """Claim due replies: list of (request_id, room, chat, text).

        Each returned row is marked "sending" first; call `finished` after
        the send. Rows left "sending" by a crash become "unconfirmed".
        """
        now = time.time() if now is None else now
        due = []
        with pc.locked_path(str(self.state_path) + ".lock"):
            rows = self._load()
            changed = False
            for rid, row in rows.items():
                if not REQUEST_ID.fullmatch(rid):
                    continue
                status = row.get("status")
                if status == "sending" and row.get("pid") != os.getpid():
                    row["status"], changed = "unconfirmed", True
                    continue
                if status not in ("pending", "submitting", "retry"):
                    continue
                text = row.get("reply") if status == "retry" else self._result(rid)
                if text is None and now - row.get("created", now) > self.timeout:
                    text = (f"OpenBot {row.get('target')} 在 {int(self.timeout // 60)} 分鐘內"
                            f"沒有回覆（{rid[:8]}）")
                    row["timed_out"] = True
                if text is None:
                    continue
                row.update(status="sending", reply=text, pid=os.getpid())
                changed = True
                due.append((rid, row["room"], row.get("chat", ""), text))
            if changed:
                self._save(rows)
        return due

    def finished(self, rid, ok, retryable=False):
        if ok:
            self._update(rid, status="delivered", sent=time.time())
            return
        with pc.locked_path(str(self.state_path) + ".lock"):
            rows = self._load()
            row = rows.get(rid)
            if not row:
                return
            row["attempts"] = int(row.get("attempts", 0)) + 1
            row["status"] = "retry" if retryable and row["attempts"] < SEND_ATTEMPTS else (
                "failed_send" if retryable else "unconfirmed")
            self._save(rows)

    def _result(self, rid):
        path = self.dir / f"{rid}.result.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            return f"OpenBot 的回覆檔無法讀取（{rid[:8]}）"
        text = data.get("text") if isinstance(data, dict) else None
        if not isinstance(text, str) or not text.strip():
            return f"OpenBot 回覆是空的（{rid[:8]}）"
        return text.strip()
