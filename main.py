"""AstrBot 插件：接收 Lucky STUN Webhook，保存并推送公网地址。"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from aiohttp import web
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, register
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

PLUGIN_NAME = "astrbot_plugin_lucky_stun"
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 18765
DEFAULT_PATH = "/lucky/stun"
DEFAULT_TEMPLATE = (
    "【Lucky STUN】规则 {ruleName} 公网地址已更新\n"
    "地址: {addr}\n"
    "IP: {ip}\n"
    "端口: {port}\n"
    "时间: {time}"
)

# Lucky / 常见别名
RULE_KEYS = ("ruleName", "rule_name", "rulename", "rule", "name")
ADDR_KEYS = ("ipAddr", "ip_addr", "ipaddr", "addr", "address", "ip")
PORT_KEYS = ("port",)
TIME_KEYS = ("time", "timestamp", "updated_at", "updatedAt")
TEST_KEYS = ("test", "is_test", "isTest", "manual", "is_manual", "isManual")
IGNORE_KEYS = {"token", "access_token", "sign", "signature"}


def _now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value).strip()


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return _as_text(value).lower() in {"1", "true", "yes", "y", "on"}


def _pick(data: dict[str, Any], keys: tuple[str, ...]) -> str:
    """按别名从表中取值，键名大小写不敏感。"""
    lowered = {str(k).lower(): v for k, v in data.items()}
    for key in keys:
        raw = lowered.get(key.lower())
        text = _as_text(raw)
        if text:
            return text
    return ""


def _split_host_port(value: str) -> tuple[str, str]:
    """从 Lucky 的 #{ipAddr}（常为 IP:端口）中拆出 host / port。"""
    value = (value or "").strip()
    if not value:
        return "", ""
    if value.startswith("["):
        closing = value.find("]")
        if closing != -1:
            host = value[1:closing]
            rest = value[closing + 1 :]
            port = rest[1:] if rest.startswith(":") else ""
            return host, port
    if value.count(":") > 1:
        host, sep, maybe_port = value.rpartition(":")
        if sep and maybe_port.isdigit():
            return host, maybe_port
        return value, ""
    if ":" in value:
        host, _, port = value.rpartition(":")
        return host, port
    return value, ""


def _normalize_path(path: str) -> str:
    path = (path or DEFAULT_PATH).strip() or DEFAULT_PATH
    if not path.startswith("/"):
        path = "/" + path
    if len(path) > 1:
        path = path.rstrip("/")
    return path


def _try_parse_json(text: str) -> dict[str, Any] | None:
    text = (text or "").strip()
    if not text or text[0] not in "{[":
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _flatten_form(form: dict[str, Any]) -> dict[str, Any]:
    """表单字段若本身是 JSON 字符串则展开。"""
    out: dict[str, Any] = {}
    for key, value in form.items():
        if isinstance(value, list) and len(value) == 1:
            value = value[0]
        text = _as_text(value)
        parsed = _try_parse_json(text)
        if parsed:
            out.update(parsed)
        else:
            out[key] = value
    return out


@register(
    "astrbot_plugin_lucky_stun",
    "msk233",
    "接收 Lucky STUN Webhook，保存并推送公网地址",
    "1.0.0",
)
class LuckyStunPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._lock = asyncio.Lock()
        self._bg_tasks: set[asyncio.Task] = set()
        self._data_dir = Path(get_astrbot_data_path()) / "plugin_data" / PLUGIN_NAME
        self._records_file = self._data_dir / "records.json"
        self._umos_file = self._data_dir / "notify_umos.json"
        try:
            self._data_dir.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            logger.error(f"Lucky STUN: 创建数据目录失败: {exc}")

    async def initialize(self):
        """启动独立 HTTP 服务，用于接收 Lucky Webhook。"""
        await self._stop_http()
        host = _as_text(self.config.get("listen_host")) or DEFAULT_HOST
        try:
            port = int(self.config.get("listen_port") or DEFAULT_PORT)
        except (TypeError, ValueError):
            port = DEFAULT_PORT
        if not (1 <= port <= 65535):
            logger.error(f"Lucky STUN: 非法端口 {port}，改用默认 {DEFAULT_PORT}")
            port = DEFAULT_PORT
        path = _normalize_path(_as_text(self.config.get("webhook_path")))

        app = web.Application(middlewares=[self._log_request])
        # 精确路径、尾斜杠、以及本端口任意路径（这是专用端口，避免 Lucky 多一个斜杠就 404）
        for method in ("GET", "POST", "PUT", "HEAD"):
            app.router.add_route(method, path, self._handle_webhook)
            if path != "/":
                app.router.add_route(method, path + "/", self._handle_webhook)
            app.router.add_route(method, f"{path}/test", self._handle_webhook)
            app.router.add_route(method, "/{tail:.*}", self._handle_webhook)

        try:
            self._runner = web.AppRunner(app)
            await self._runner.setup()
            self._site = web.TCPSite(self._runner, host, port)
            await self._site.start()
            logger.info(
                f"Lucky STUN: Webhook 已监听 http://{host}:{port}{path} "
                f"(同时接受 GET/POST；本端口其它路径也会接收)"
            )
        except Exception as exc:
            logger.error(f"Lucky STUN: HTTP 服务启动失败: {exc}", exc_info=True)
            await self._stop_http()

    async def terminate(self):
        """卸载/重载时关闭 HTTP，避免端口占用。"""
        for task in list(self._bg_tasks):
            task.cancel()
        self._bg_tasks.clear()
        await self._stop_http()
        logger.info("Lucky STUN: 插件已停止")

    async def _stop_http(self):
        if self._site is not None:
            try:
                await self._site.stop()
            except Exception as exc:
                logger.warning(f"Lucky STUN: 停止 site 失败: {exc}")
            self._site = None
        if self._runner is not None:
            try:
                await self._runner.cleanup()
            except Exception as exc:
                logger.warning(f"Lucky STUN: 清理 runner 失败: {exc}")
            self._runner = None

    # ------------------------------------------------------------------
    # Webhook
    # ------------------------------------------------------------------

    @web.middleware
    async def _log_request(self, request: web.Request, handler):
        logger.info(
            f"Lucky STUN: 收到 {request.method} {request.path_qs} from {request.remote}"
        )
        return await handler(request)

    async def _handle_webhook(self, request: web.Request) -> web.Response:
        try:
            if not self._check_token(request):
                logger.warning(f"Lucky STUN: token 校验失败，来源 {request.remote}")
                return self._json_response(False, "unauthorized", status=401)

            payload = await self._parse_payload(request)
            is_test = self._is_manual_test(request, payload)
            record = self._normalize_record(payload)
            # 无规则/地址的请求视为连通性探测，直接成功，方便 Lucky 测接口
            if not record["ruleName"] and not record["addr"] and not record["ip"]:
                return self._json_response(True, "pong")

            if not record["ruleName"]:
                record["ruleName"] = "default"

            changed, saved = await self._upsert_record(record)
            should_notify = self._should_notify(changed, is_test)
            if should_notify:
                task = asyncio.create_task(self._push_record(saved, is_test=is_test))
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)

            msg = "notified" if should_notify else "saved"
            if is_test:
                msg = f"{msg} (test)"
            return self._json_response(True, msg)
        except Exception as exc:
            logger.error(f"Lucky STUN: 处理 Webhook 异常: {exc}", exc_info=True)
            return self._json_response(False, f"error: {exc}", status=500)

    def _check_token(self, request: web.Request) -> bool:
        expected = _as_text(self.config.get("webhook_token"))
        if not expected:
            return True
        auth = request.headers.get("Authorization", "").strip()
        if auth == expected:
            return True
        if auth.lower().startswith("bearer ") and auth[7:].strip() == expected:
            return True
        for header in ("X-Token", "X-Webhook-Token", "Token"):
            if request.headers.get(header, "").strip() == expected:
                return True
        query_token = (
            request.query.get("token") or request.query.get("access_token") or ""
        )
        return query_token.strip() == expected

    def _is_manual_test(self, request: web.Request, payload: dict[str, Any]) -> bool:
        if request.path.rstrip("/").endswith("/test"):
            return True
        header = request.headers.get("X-Lucky-Test", "")
        if _truthy(header):
            return True
        for key in ("test", "manual", "is_test"):
            if _truthy(request.query.get(key)):
                return True
        for key in TEST_KEYS:
            if key in payload and _truthy(payload.get(key)):
                return True
        return False

    async def _parse_payload(self, request: web.Request) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        # query 始终并入，兼容 Lucky GET 测试
        for key, value in request.query.items():
            if key.lower() in IGNORE_KEYS:
                continue
            payload[key] = value

        raw = b""
        try:
            raw = await request.read()
        except Exception as exc:
            logger.warning(f"Lucky STUN: 读取请求体失败: {exc}")

        if raw:
            text = raw.decode("utf-8", errors="replace").strip()
            parsed = _try_parse_json(text)
            if parsed:
                payload.update(parsed)
            else:
                content_type = (request.content_type or "").lower()
                if (
                    "x-www-form-urlencoded" in content_type
                    or "form-data" in content_type
                    or "=" in text
                ):
                    form = {k: v[-1] if v else "" for k, v in parse_qs(text).items()}
                    payload.update(_flatten_form(form))
                elif text:
                    # 无法识别时保留原文，避免直接丢数据
                    payload.setdefault("raw", text)

        return {k: v for k, v in payload.items() if str(k).lower() not in IGNORE_KEYS}

    def _normalize_record(self, payload: dict[str, Any]) -> dict[str, str]:
        rule_name = _pick(payload, RULE_KEYS)
        ip_addr = _pick(payload, ADDR_KEYS)
        port = _pick(payload, PORT_KEYS)
        time_text = _pick(payload, TIME_KEYS) or _now_text()

        host, parsed_port = _split_host_port(ip_addr)
        ip = host or (ip_addr if ip_addr and not port else "")
        if parsed_port and not port:
            port = parsed_port

        if ip and port:
            addr = f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"
        else:
            addr = ip_addr or ip or port

        if not ip and addr:
            host2, port2 = _split_host_port(addr)
            if host2:
                ip = host2
            if port2 and not port:
                port = port2

        return {
            "ruleName": rule_name,
            "ip": ip,
            "port": port,
            "addr": addr,
            "ipAddr": ip_addr or addr,
            "time": time_text,
            "updated_at": _now_text(),
        }

    def _should_notify(self, changed: bool, is_test: bool) -> bool:
        if is_test:
            return bool(self.config.get("notify_on_manual_test", True))
        if self.config.get("notify_on_change_only", True):
            return changed
        return True

    async def _upsert_record(
        self, record: dict[str, str]
    ) -> tuple[bool, dict[str, str]]:
        async with self._lock:
            records = self._read_json(self._records_file, {})
            if not isinstance(records, dict):
                records = {}
            old = records.get(record["ruleName"]) or {}
            old_addr = _as_text(old.get("addr")) if isinstance(old, dict) else ""
            new_addr = _as_text(record.get("addr"))
            changed = old_addr != new_addr
            records[record["ruleName"]] = record
            self._write_json(self._records_file, records)
            return changed, record

    async def _push_record(self, record: dict[str, str], is_test: bool = False):
        umos = self._all_umos()
        if not umos:
            logger.warning("Lucky STUN: 没有配置推送 UMO，已保存地址但未推送")
            return
        text = self._render_template(record, is_test=is_test)
        for umo in umos:
            try:
                chain = MessageChain().message(text)
                ok = await self.context.send_message(umo, chain)
                if ok:
                    logger.info(f"Lucky STUN: 已推送到 {umo}")
                else:
                    logger.warning(
                        f"Lucky STUN: 推送未成功（平台未找到或发送失败）: {umo}"
                    )
            except Exception as exc:
                logger.error(f"Lucky STUN: 推送到 {umo} 失败: {exc}", exc_info=True)

    def _render_template(self, record: dict[str, str], is_test: bool = False) -> str:
        template = _as_text(self.config.get("message_template")) or DEFAULT_TEMPLATE
        values = {
            "ruleName": record.get("ruleName", ""),
            "ipAddr": record.get("ipAddr") or record.get("addr", ""),
            "ip": record.get("ip", ""),
            "port": record.get("port", ""),
            "time": record.get("time") or record.get("updated_at", ""),
            "addr": record.get("addr", ""),
        }
        try:
            text = template.format(**values)
        except Exception:
            text = DEFAULT_TEMPLATE.format(**values)
        if is_test:
            text = f"[测试] {text}"
        return text

    @staticmethod
    def _json_response(success: bool, message: str, status: int = 200) -> web.Response:
        # Lucky 成功字符串常填 "success": true，必须出现在 JSON 文本里
        # X-AstrBot-Lucky-Stun 用来确认打到的是本插件，而不是别的 18765 服务
        return web.json_response(
            {"success": success, "message": message},
            status=status,
            headers={"X-AstrBot-Lucky-Stun": "1"},
        )

    # ------------------------------------------------------------------
    # 命令
    # ------------------------------------------------------------------

    @filter.command("stun", alias={"穿透"})
    async def stun_query(self, event: AstrMessageEvent):
        """查询 Lucky STUN 当前公网地址。用法：/stun  或  /stun 规则名"""
        if not self._can_query(event):
            yield event.plain_result("仅管理员可查询 STUN 地址。")
            return
        arg = self._command_arg(event, ("stun", "穿透")).strip()
        if arg in {"帮助", "help", "?"}:
            yield event.plain_result(self._help_text())
            return
        records = self._read_json(self._records_file, {})
        if not isinstance(records, dict) or not records:
            yield event.plain_result(
                "暂无 STUN 记录。请先在 Lucky 中触发一次 Webhook。\n"
                "需要用法说明请发送 /stun 帮助"
            )
            return
        if not arg:
            yield event.plain_result(self._format_all(records))
            return
        matched = self._find_record(records, arg)
        if not matched:
            names = "、".join(records.keys())
            yield event.plain_result(f"未找到规则「{arg}」。当前规则：{names}")
            return
        name, rec = matched
        yield event.plain_result(self._format_one(name, rec))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("stun绑定", alias={"穿透绑定"})
    async def stun_bind(self, event: AstrMessageEvent):
        """把当前会话加入 STUN 推送列表（仅管理员）"""
        if not event.is_admin():
            yield event.plain_result("仅管理员可绑定推送会话。")
            return
        umo = event.unified_msg_origin
        added = await self._bind_umo(umo)
        umos = self._all_umos()
        lines = [
            "已绑定当前会话。" if added else "当前会话已在推送列表中。",
            f"UMO: {umo}",
            "当前推送列表：",
        ]
        if umos:
            lines.extend(f"- {item}" for item in umos)
        else:
            lines.append("- （空）")
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("stun解绑", alias={"穿透解绑"})
    async def stun_unbind(self, event: AstrMessageEvent):
        """把当前会话从 STUN 推送列表移除（仅管理员）"""
        if not event.is_admin():
            yield event.plain_result("仅管理员可解绑推送会话。")
            return
        umo = event.unified_msg_origin
        removed = await self._unbind_umo(umo)
        umos = self._all_umos()
        if removed:
            head = "已从推送列表移除当前会话。"
        else:
            head = "当前会话不在推送列表中。"
        lines = [head, f"UMO: {umo}", "当前推送列表："]
        if umos:
            lines.extend(f"- {item}" for item in umos)
        else:
            lines.append("- （空）")
        yield event.plain_result("\n".join(lines))

    @filter.command("stun删除", alias={"穿透删除", "stun删", "穿透删"})
    async def stun_delete(self, event: AstrMessageEvent):
        """删除一条已保存的 STUN 记录。用法：/stun删除 规则名  或  /stun删除 1"""
        if not self._can_delete(event):
            yield event.plain_result("仅管理员可删除 STUN 记录。")
            return
        arg = self._command_arg(
            event, ("stun删除", "穿透删除", "stun删", "穿透删")
        ).strip()
        if not arg:
            yield event.plain_result(
                "用法：/stun删除 规则名\n也可以用 /stun 列表里的序号，例如 /stun删除 1"
            )
            return
        deleted = await self._delete_record(arg)
        if not deleted:
            records = self._read_json(self._records_file, {})
            names = (
                "、".join(records.keys())
                if isinstance(records, dict) and records
                else "（无）"
            )
            yield event.plain_result(f"未找到规则「{arg}」。当前规则：{names}")
            return
        name, rec = deleted
        addr = rec.get("addr") or rec.get("ipAddr") or "-"
        yield event.plain_result(f"已删除规则「{name}」。\n原地址: {addr}")

    def _can_query(self, event: AstrMessageEvent) -> bool:
        if self.config.get("allow_query_all", True):
            return True
        return bool(event.is_admin())

    def _can_delete(self, event: AstrMessageEvent) -> bool:
        if self.config.get("allow_delete_all", False):
            return True
        return bool(event.is_admin())

    def _command_arg(self, event: AstrMessageEvent, names: tuple[str, ...]) -> str:
        text = (event.message_str or "").strip()
        text = re.sub(r"\s+", " ", text)
        if text.startswith("/"):
            text = text[1:].strip()
        lower = text.lower()
        for name in names:
            if text == name or lower == name.lower():
                return ""
            prefix = f"{name} "
            if text.startswith(prefix) or lower.startswith(name.lower() + " "):
                return text[len(name) :].strip()
        parts = text.split(" ", 1)
        return parts[1].strip() if len(parts) > 1 else ""

    def _help_text(self) -> str:
        path = _normalize_path(_as_text(self.config.get("webhook_path")))
        port = self.config.get("listen_port") or DEFAULT_PORT
        return (
            "Lucky STUN 插件命令：\n"
            "/stun 或 /穿透 ：列出全部规则当前地址\n"
            "/stun 规则名 ：查询单条规则\n"
            "/stun绑定 ：把当前会话加入推送列表（管理员）\n"
            "/stun解绑 ：从推送列表移除当前会话（管理员）\n"
            "/stun删除 规则名 ：删除一条已保存记录（默认管理员）\n"
            "/stun删除 1 ：按 /stun 列表序号删除\n"
            "先发 /sid 可查看当前 UMO。\n"
            f"Webhook 默认路径：http://<AstrBot内网IP>:{port}{path}"
        )

    def _format_all(self, records: dict[str, Any]) -> str:
        lines = [f"当前 STUN 规则共 {len(records)} 条："]
        for index, (name, rec) in enumerate(records.items(), start=1):
            if not isinstance(rec, dict):
                continue
            addr = rec.get("addr") or rec.get("ipAddr") or "-"
            ts = rec.get("time") or rec.get("updated_at") or "-"
            lines.append(f"{index}. {name}\n   地址: {addr}\n   时间: {ts}")
        return "\n".join(lines)

    def _format_one(self, name: str, rec: dict[str, Any]) -> str:
        addr = rec.get("addr") or rec.get("ipAddr") or "-"
        ip = rec.get("ip") or "-"
        port = rec.get("port") or "-"
        ts = rec.get("time") or rec.get("updated_at") or "-"
        return f"规则: {name}\n地址: {addr}\nIP: {ip}\n端口: {port}\n时间: {ts}"

    def _find_record(
        self, records: dict[str, Any], query: str
    ) -> tuple[str, dict[str, Any]] | None:
        if query.isdigit():
            index = int(query)
            items = [
                (name, rec) for name, rec in records.items() if isinstance(rec, dict)
            ]
            if 1 <= index <= len(items):
                return items[index - 1]
        if query in records and isinstance(records[query], dict):
            return query, records[query]
        lowered = query.lower()
        for name, rec in records.items():
            if name.lower() == lowered and isinstance(rec, dict):
                return name, rec
        hits = [
            (name, rec)
            for name, rec in records.items()
            if lowered in name.lower() and isinstance(rec, dict)
        ]
        if len(hits) == 1:
            return hits[0]
        return None

    async def _delete_record(self, query: str) -> tuple[str, dict[str, Any]] | None:
        async with self._lock:
            records = self._read_json(self._records_file, {})
            if not isinstance(records, dict) or not records:
                return None
            matched = self._find_record(records, query)
            if not matched:
                return None
            name, rec = matched
            records.pop(name, None)
            self._write_json(self._records_file, records)
            return name, rec

    # ------------------------------------------------------------------
    # 持久化：插件 data 目录，避免更新插件时被覆盖
    # ------------------------------------------------------------------

    def _all_umos(self) -> list[str]:
        cfg = self.config.get("notify_umos") or []
        if isinstance(cfg, str):
            cfg = [cfg]
        persisted = self._read_json(self._umos_file, [])
        if not isinstance(persisted, list):
            persisted = []
        seen: set[str] = set()
        result: list[str] = []
        for item in list(cfg) + list(persisted):
            umo = _as_text(item)
            if umo and umo not in seen:
                seen.add(umo)
                result.append(umo)
        return result

    async def _bind_umo(self, umo: str) -> bool:
        umo = _as_text(umo)
        if not umo:
            return False
        async with self._lock:
            persisted = self._read_json(self._umos_file, [])
            if not isinstance(persisted, list):
                persisted = []
            existed = umo in [_as_text(x) for x in persisted]
            if not existed:
                persisted.append(umo)
                self._write_json(self._umos_file, persisted)
            added_cfg = self._sync_umos_to_config(persisted)
            return (not existed) or added_cfg

    async def _unbind_umo(self, umo: str) -> bool:
        umo = _as_text(umo)
        async with self._lock:
            persisted = self._read_json(self._umos_file, [])
            if not isinstance(persisted, list):
                persisted = []
            new_list = [x for x in persisted if _as_text(x) != umo]
            removed_file = len(new_list) != len(persisted)
            if removed_file:
                self._write_json(self._umos_file, new_list)
            removed_cfg = self._remove_umo_from_config(umo)
            return removed_file or removed_cfg

    def _sync_umos_to_config(self, umos: list[Any]) -> bool:
        """绑定结果写回 WebUI 配置，方便面板里看到。"""
        cfg = self.config.get("notify_umos") or []
        if isinstance(cfg, str):
            cfg = [cfg]
        merged: list[str] = []
        seen: set[str] = set()
        for item in list(cfg) + [_as_text(x) for x in umos]:
            text = _as_text(item)
            if text and text not in seen:
                seen.add(text)
                merged.append(text)
        if merged == [_as_text(x) for x in cfg]:
            return False
        try:
            self.config["notify_umos"] = merged
            self.config.save_config()
            return True
        except Exception as exc:
            logger.warning(f"Lucky STUN: 回写 notify_umos 配置失败: {exc}")
            return False

    def _remove_umo_from_config(self, umo: str) -> bool:
        cfg = self.config.get("notify_umos") or []
        if isinstance(cfg, str):
            cfg = [cfg]
        new_cfg = [x for x in cfg if _as_text(x) != umo]
        if len(new_cfg) == len(list(cfg)):
            return False
        try:
            self.config["notify_umos"] = new_cfg
            self.config.save_config()
            return True
        except Exception as exc:
            logger.warning(f"Lucky STUN: 回写 notify_umos 配置失败: {exc}")
            return False

    def _read_json(self, path: Path, default: Any) -> Any:
        try:
            if not path.exists():
                return default
            with path.open("r", encoding="utf-8") as fh:
                return json.load(fh)
        except Exception as exc:
            logger.error(f"Lucky STUN: 读取 {path} 失败: {exc}")
            return default

    def _write_json(self, path: Path, data: Any) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".tmp")
            with tmp.open("w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
            tmp.replace(path)
        except Exception as exc:
            logger.error(f"Lucky STUN: 写入 {path} 失败: {exc}")
