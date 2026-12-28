# -*- coding: utf-8 -*-
"""告警引擎 + 邮件发送线程。

AlertEngine  消费 (kind, server_cfg, payload) 事件，按配置去抖/去重后生成邮件
             放入 outbox 并写 events 日志。
MailSender   持续扫描 outbox，通过 Mine Mail MCP 发送（失败自动重试）。
"""
import threading, time, queue, traceback
from datetime import datetime

from . import config, store, mailer as mailer_mod

KINDS = {"mc_down", "mc_recovery", "cpu_alert", "mem_alert", "internal", "manual_test"}

def _now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def _fmt_mem(kb):
    if kb >= 1048576:
        return f"{kb / 1048576:.2f} GB"
    return f"{kb / 1024:.0f} MB"

class AlertEngine(threading.Thread):
    def __init__(self, out_q: queue.Queue, cfg_provider):
        super().__init__(name="alert-engine", daemon=True)
        self.q = out_q
        self.cfg = cfg_provider
        self._stop = threading.Event()
        self._down_sent = {}      # server key -> last sent ts
        self._cpu_sent = {}       # pid -> ts
        self._mem_sent = 0.0
        self.mcp_reachable = None      # None=未知 True/False 最近一次探测
        self.mcp_last_probe = 0.0
        self.lock = threading.RLock()

    def stop(self):
        self._stop.set()

    def probe_mcp(self):
        """轻量探测 MCP 是否在线（供网页显示），同步执行但带节流。"""
        now = time.time()
        if now - self.mcp_last_probe < 30:
            return self.mcp_reachable
        self.mcp_last_probe = now
        ok = False
        try:
            c = mailer_mod.MCPClient(self.cfg().get("mail", {}).get("mcp_url",
                                    "http://127.0.0.1:46321/mcp"))
            c.initialize()
            ok = bool(c.tools)
        except Exception:
            ok = False
        with self.lock:
            self.mcp_reachable = ok
        return ok

    # ---------------- 公共入口 ----------------
    def send_manual_test(self):
        """网页“发送测试邮件”按钮。"""
        a = self.cfg().get("alerts", {})
        subj = "【ProcWatch 监控测试】邮件链路正常"
        body = (
            "这是一封来自 ProcWatch 监控程序的测试邮件。\n"
            f"发送时间：{_now_str()}\n"
            f"收件人：{a.get('recipient_email', '')}\n\n"
            "如果你收到了这封邮件，说明 Mine Mail MCP 报警链路已打通。"
        )
        store.enqueue_mail(subj, body)
        store.add_event("manual_test", subj, "已放入发件队列", "info")
        return True

    def simulate_mc_down(self):
        """网页“模拟宕机告警”按钮：直接入队一封告警邮件，用于验证整条链路。"""
        a = self.cfg().get("alerts", {})
        subj = "【ProcWatch 模拟告警】测试 MC 服务器宕机通知"
        body = (
            "这是一封模拟的“MC 服务器宕机”告警邮件，用于验证报警链路。\n"
            f"发送时间：{_now_str()}\n\n"
            f"服务器：测试服务器 (127.0.0.1:25565)\n"
            "状态：端口连续探测失败（模拟）"
        )
        store.enqueue_mail(subj, body)
        store.add_event("manual_test", subj, "模拟宕机告警已入队", "alert")
        return True

    def status(self) -> dict:
        # 后台异步探测 MCP，避免阻塞 /api/status（本机无监听端口时拒绝连接可能耗时数秒）
        if time.time() - self.mcp_last_probe > 30:
            threading.Thread(target=self.probe_mcp, daemon=True).start()
        p = store.pending_mails()
        return {
            "mcp_reachable": self.mcp_reachable,
            "pending_mails": len(p),
            "alerts_enabled": {
                "mc_down": self.cfg().get("alerts", {}).get("mc_down", True),
                "mc_recovery": self.cfg().get("alerts", {}).get("mc_recovery", False),
                "high_cpu": self.cfg().get("alerts", {}).get("high_cpu_alert", False),
                "high_mem": self.cfg().get("alerts", {}).get("high_mem_alert", False),
            }
        }

    # ---------------- 主循环 ----------------
    def run(self):
        while not self._stop.is_set():
            try:
                kind, srv, payload = self.q.get(timeout=1.0)
            except queue.Empty:
                continue
            try:
                self._handle(kind, srv, payload)
            except Exception as e:
                store.add_event("internal", "alert engine error",
                                repr(e) + traceback.format_exc()[:800], "error")
        # 退出前不丢数据（已在 store 中）

    def _handle(self, kind: str, srv: dict, payload: dict):
        cfg = self.cfg()
        a = cfg.get("alerts", {})
        recipient = a.get("recipient_email", "")
        if kind == "mc_down":
            if not a.get("mc_down", True):
                return
            name = srv.get("name", "")
            host = srv.get("host", "")
            port = srv.get("port", "")
            key = f"{host}:{port}"
            now = time.time()
            resend_min = int(a.get("resend_interval_min", 0) or 0)
            with self.lock:
                last = self._down_sent.get(key, 0)
                if last and resend_min == 0:
                    return                       # 已在告警，不重复
                if resend_min > 0 and now - last < resend_min * 60:
                    return
                self._down_sent[key] = now
            err = payload.get("last_error", "")
            subj = f"【服务器告警】{name or key} 疑似宕机"
            body = (
                "ProcWatch 检测到 MC 服务器可能宕机：\n\n"
                f"服务器：{name or key}\n"
                f"地址：{host}:{port}\n"
                f"判定时间：{_now_str()}\n"
                f"连续失败次数：{payload.get('fails', '')}（阈值 {cfg.get('mc', {}).get('fail_threshold', 3)}）\n"
                f"最近错误：{err}\n\n"
                "请及时检查服务器状态。"
            )
            store.enqueue_mail(subj, body)
            store.add_event("mc_down", subj, f"{host}:{port} " + err[:120], "alert")

        elif kind == "mc_recovery":
            if not a.get("mc_recovery", False):
                return
            name = srv.get("name", "")
            host = srv.get("host", "")
            port = srv.get("port", "")
            key = f"{host}:{port}"
            with self.lock:
                had_down = self._down_sent.pop(key, None)
            if not had_down:
                return   # 之前没有报过宕机，不发恢复
            subj = f"【服务器恢复】{name or key} 已恢复正常"
            body = (
                "ProcWatch 检测到服务器已恢复：\n\n"
                f"服务器：{name or key}\n"
                f"地址：{host}:{port}\n"
                f"恢复时间：{_now_str()}\n"
                f"探测延迟：{payload.get('latency_ms')} ms\n"
            )
            store.enqueue_mail(subj, body)
            store.add_event("mc_recovery", subj, f"{host}:{port} 恢复", "ok")

        elif kind == "cpu_alert":
            if not a.get("high_cpu_alert", False):
                return
            pid = payload.get("pid")
            now = time.time()
            with self.lock:
                last = self._cpu_sent.get(pid, 0)
                if now - last < 1800:
                    return
                self._cpu_sent[pid] = now
            name = payload.get("name", "?")
            subj = f"【资源告警】进程 {name} 持续高 CPU"
            body = (
                "ProcWatch 检测到进程持续占用过高 CPU：\n\n"
                f"进程：{name} (PID {pid})\n"
                f"平均占用：{payload.get('avg_pct')}% (阈值 {payload.get('threshold')}%)\n"
                f"持续时长：{payload.get('duration_s', 0)} 秒\n"
                f"时间：{_now_str()}"
            )
            store.enqueue_mail(subj, body)
            store.add_event("cpu_alert", subj, f"{name} {payload.get('avg_pct')}%", "alert")

        elif kind == "mem_alert":
            if not a.get("high_mem_alert", False):
                return
            now = time.time()
            with self.lock:
                if now - self._mem_sent < 1800:
                    return
                self._mem_sent = now
            subj = "【资源告警】系统内存占用过高"
            body = (
                "ProcWatch 检测到系统内存持续偏高：\n\n"
                f"内存占用：{payload.get('mem_pct')}% (阈值 {payload.get('threshold')}%)\n"
                f"时间：{_now_str()}"
            )
            store.enqueue_mail(subj, body)
            store.add_event("mem_alert", subj, f"{payload.get('mem_pct')}%", "alert")

        elif kind == "internal":
            store.add_event("internal", "内部错误", str(payload.get("error", ""))[:500], "error")


class MailSender(threading.Thread):
    """扫描 outbox 发送邮件；MCP 未开启时保持 pending 并按间隔重试。"""
    def __init__(self, cfg_provider):
        super().__init__(name="mail-sender", daemon=True)
        self.cfg = cfg_provider
        self._stop = threading.Event()
        self.sending = False

    def stop(self):
        self._stop.set()

    def run(self):
        while not self._stop.is_set():
            try:
                cfg = self.cfg()
                url = cfg.get("mail", {}).get("mcp_url", "http://127.0.0.1:46321/mcp")
                retry = max(int(cfg.get("mail", {}).get("retry_interval_s", 60) or 60), 15)
                recipient = cfg.get("alerts", {}).get("recipient_email", "")
                mails = store.pending_mails()
                for m in mails:
                    if self._stop.is_set():
                        break
                    self.sending = True
                    try:
                        c = mailer_mod.MCPClient(url)
                        c.initialize()
                        res = c.send(m["subject"], m["body"], recipient)
                        store.mark_mail(m["id"], "sent")
                        store.add_event("mail_sent", m["subject"],
                                        f"通过 Mine Mail 发送成功 (draft={res.get('draft_ref')})", "ok")
                    except mailer_mod.MailError as e:
                        msg = str(e)
                        # 尝试次数有限报错提醒，避免日志爆炸
                        store.mark_mail(m["id"], "pending", msg)
                        if m["attempts"] < 3 or m["attempts"] % 10 == 0:
                            store.add_event("mail_failed", m["subject"],
                                            f"第{m['attempts'] + 1}次失败: {msg[:300]}", "error")
                    except Exception as e:
                        store.mark_mail(m["id"], "pending", repr(e)[:300])
                        if m["attempts"] < 3 or m["attempts"] % 10 == 0:
                            store.add_event("mail_failed", m["subject"],
                                            f"异常: {repr(e)[:300]}", "error")
                    finally:
                        self.sending = False
                    self._stop.wait(2)
                self._stop.wait(retry)
            except Exception:
                self._stop.wait(30)
