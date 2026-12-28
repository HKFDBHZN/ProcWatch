# -*- coding: utf-8 -*-
"""Mine Mail MCP 邮件发送客户端。

Mine Mail 桌面版开启 “设置 → Agent 配置 → 开启 MCP（含发送邮件）”后，
本机暴露 Streamable HTTP MCP: http://127.0.0.1:46321/mcp
本模块用最小 JSON-RPC 客户端对话：
  initialize -> notifications/initialized -> tools/list
  -> list_accounts -> create_draft -> send_draft
参数按 tools/list 返回的 inputSchema 做“已知键优先 + 语义推断”装配，
兼容 mine-mail 1.4.x（account_id/subject/body_text/to、
  draft_id/confirmed_recipients/expected_local_version）。
"""
import json, time, urllib.request, urllib.error

_TIMEOUT = 10

class MailError(Exception):
    pass

def _parse_body(raw: bytes, ctype: str):
    """MCP Streamable HTTP 可能返回空 body、纯 JSON 或 SSE 流；容错解析。"""
    if raw is None:
        return {}
    text = raw.decode("utf-8", "replace").strip()
    if not text:
        return {}
    if ctype and "text/event-stream" in ctype.lower():
        payload = None
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                d = line[5:].strip()
                if d:
                    payload = d
        if payload is None:
            return {}
        try:
            return json.loads(payload)
        except Exception:
            return {}
    try:
        return json.loads(text)
    except Exception:
        return {}

def _post(url: str, body: dict, session_id: str = None, timeout: float = _TIMEOUT):
    data = json.dumps(body).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
        ctype = resp.headers.get("Content-Type") or ""
        sid = resp.headers.get("Mcp-Session-Id")
        payload = _parse_body(resp.read(), ctype)
        return payload, sid
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8", "replace")[:500]
        except Exception:
            detail = ""
        raise MailError(f"MCP HTTP {e.code}: {detail}")
    except urllib.error.URLError as e:
        raise MailError(f"MCP 连接失败(未开启?): {e.reason}")


class MCPClient:
    def __init__(self, url: str):
        self.url = url
        self.session_id = None
        self.server_info = None
        self.tools = {}
        self._req_id = 0

    def _next(self):
        self._req_id += 1
        return self._req_id

    def call(self, method: str, params: dict = None, notify: bool = False):
        body = {"jsonrpc": "2.0", "method": method}
        if not notify:
            body["id"] = self._next()
        if params is not None:
            body["params"] = params
        payload, sid = _post(self.url, body, self.session_id)
        if sid:
            self.session_id = sid
        if not notify:
            err = payload.get("error")
            if err:
                raise MailError(f"MCP {method} 错误: {err.get('code')} {err.get('message')}")
            return payload.get("result")

    def initialize(self):
        res = self.call("initialize", {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "ProcWatch", "version": "1.0.0"},
        })
        if not res:
            raise MailError("initialize 无返回")
        self.server_info = res.get("serverInfo", {})
        try:
            self.call("notifications/initialized", {}, notify=True)
        except MailError:
            pass
        self.load_tools()

    def load_tools(self):
        res = self.call("tools/list") or {}
        for t in res.get("tools", []):
            name = t.get("name")
            if name:
                self.tools[name] = t.get("inputSchema") or {}

    def tool_exists(self, name: str) -> bool:
        return name in self.tools

    # ---------------- 参数装配 ----------------
    @staticmethod
    def _props(schema: dict):
        return schema.get("properties") or {}

    def _pick(self, schema: dict, candidates):
        props = self._props(schema)
        lower = {k.lower(): k for k in props}
        for cand in candidates:
            if cand in props:
                return cand
            if cand.lower() in lower:
                return lower[cand.lower()]
        return None

    def _fill(self, schema: dict, p: dict, candidates, value):
        key = self._pick(schema, candidates)
        if key:
            p[key] = value
        return key

    def _fill_required(self, schema: dict, p: dict, values: dict):
        """剩余必需字段按名字语义补位。values: 候选片段 -> 值"""
        props = self._props(schema)
        for req in (schema.get("required") or []):
            if req in p or req not in props:
                continue
            rl = req.lower()
            for frag, val in values.items():
                if frag in rl:
                    p[req] = val
                    break

    def _params_for_create(self, account_id, subject, body, recipient):
        schema = self.tools.get("create_draft") or {}
        p = {}
        self._fill(schema, p, ["account_id", "accountId", "account", "accountID"], account_id)
        self._fill(schema, p, ["subject", "title", "Subject"], subject)
        self._fill(schema, p, ["body_text", "body", "plainText", "content", "text", "markdown", "Body"], body)
        self._fill(schema, p, ["to", "recipients", "toAddresses", "To", "addresses", "targets"], [recipient])
        self._fill_required(schema, p, {"account": account_id, "subject": subject, "title": subject,
                                        "recipient": [recipient], "address": [recipient],
                                        "body": body, "text": body, "content": body})
        return p

    def _params_for_send(self, account_id, draft_ref, version, recipient):
        schema = self.tools.get("send_draft") or {}
        p = {}
        self._fill(schema, p, ["account_id", "accountId", "account"], account_id)
        self._fill(schema, p, ["draft_id", "draftId", "draft", "draftID"], draft_ref)
        self._fill(schema, p, ["expected_local_version", "expectedVersion", "version"], int(version or 0))
        self._fill(schema, p, ["confirmed_recipients", "recipients", "to", "toAddresses", "addresses"], [recipient])
        self._fill_required(schema, p, {"account": account_id, "draft": draft_ref,
                                        "recipient": [recipient], "address": [recipient],
                                        "version": int(version or 0)})
        return p

    # ---------------- 调用 ----------------
    def accounts(self):
        res = self.call("tools/call", {"name": "list_accounts", "arguments": {}}) or {}
        items = self._content_items(res)
        flat = []
        for it in items:
            if isinstance(it, dict) and isinstance(it.get("accounts"), list):
                flat.extend(it["accounts"])
            else:
                flat.append(it)
        return flat

    def _content_items(self, call_result):
        items = []
        for c in (call_result.get("content") or []):
            if c.get("type") == "text":
                try:
                    items.append(json.loads(c["text"]))
                except Exception:
                    items.append({"raw": c.get("text")})
        return items

    @staticmethod
    def _dig(item: dict, keys):
        """在返回对象里多级找值：支持直接键、draft 子对象等。"""
        if not isinstance(item, dict):
            return None
        for k in keys:
            v = item.get(k)
            if v is not None:
                return v
        for sub in ("draft", "result", "data"):
            v = item.get(sub)
            if isinstance(v, dict):
                for k in keys:
                    if v.get(k) is not None:
                        return v[k]
        return None

    def send(self, subject: str, body: str, recipient: str, account_id: str = None) -> dict:
        if not self.tool_exists("create_draft") or not self.tool_exists("send_draft"):
            raise MailError("MCP 未暴露 create_draft/send_draft —— 请在 Mine Mail Agent 配置里勾选“发送邮件”权限")
        if not account_id:
            accs = self.accounts()
            if not accs:
                raise MailError("list_accounts 无可用账户")
            acc = accs[0] if isinstance(accs[0], dict) else {}
            account_id = self._dig(acc, ["account_id", "accountId", "id"])
            if not account_id:
                raise MailError("无法从账户信息识别 account_id: " + json.dumps(accs[0], ensure_ascii=False)[:300])
        cp = self._params_for_create(account_id, subject, body, recipient)
        res = self.call("tools/call", {"name": "create_draft", "arguments": cp}) or {}
        items = self._content_items(res)
        draft_ref = None
        version = None
        for it in items:
            if not isinstance(it, dict):
                continue
            draft_ref = self._dig(it, ["draft_id", "draftId", "id"])
            version = self._dig(it, ["expected_local_version", "version", "local_version"])
            if draft_ref:
                break
        if not draft_ref:
            raise MailError("create_draft 未返回草稿 id。返回: " + json.dumps(items, ensure_ascii=False)[:500])
        if version is None:
            raise MailError("create_draft 未返回草稿版本(expected_local_version)。返回: "
                            + json.dumps(items, ensure_ascii=False)[:500])
        sp = self._params_for_send(account_id, draft_ref, version, recipient)
        res2 = self.call("tools/call", {"name": "send_draft", "arguments": sp}) or {}
        return {
            "account_id": account_id,
            "draft_ref": draft_ref,
            "expected_local_version": version,
            "created": items,
            "send_result": self._content_items(res2),
        }
