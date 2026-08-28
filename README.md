# astrbot_plugin_lucky_stun

接收 [Lucky](https://lucky666.cn/) STUN 内网穿透的 Webhook，记录最新的公网地址，并通过 AstrBot 主动推送到私聊或群。支持使用命令查询。

适用环境：AstrBot v4.18.0+。

## 功能

- 插件启动后在可配置的 `host:port/path` 上监听 HTTP（默认 `0.0.0.0:18765`，路径 `/lucky/stun`）
- 可选 Token：校验 `Authorization: Bearer` 或 query `token`
- 按规则名覆盖保存最新 `ip`、`port`、`addr`、`updated_at`
- 推送到多个私聊 + 群
- 命令查询 / 绑定 / 解绑 / 删除记录

数据位置：`data/plugin_data/astrbot_plugin_lucky_stun/`

## 安装

把本插件放到 AstrBot 的插件目录：

```text
AstrBot/data/plugins/astrbot_plugin_lucky_stun/
```

可用 git：

```bash
cd AstrBot/data/plugins
git clone https://github.com/15963360/astrbot_plugin_lucky_stun.git astrbot_plugin_lucky_stun
```

或在 AstrBot WebUI → 插件管理 → 安装插件。

依赖为 `aiohttp`。如需单独安装：

```bash
pip install -r requirements.txt
```

然后在 WebUI 启用插件。日志里应出现类似：

```text
Lucky STUN: Webhook 已监听 http://0.0.0.0:18765/lucky/stun
```

## 配置

| 配置项 | 说明 | 默认 |
| --- | --- | --- |
| `listen_host` | 监听地址。局域网接收保持 `0.0.0.0` | `0.0.0.0` |
| `listen_port` | 监听端口 | `18765` |
| `webhook_path` | 路径 | `/lucky/stun` |
| `webhook_token` | 可选。填了就必须在 Lucky 请求里带上 | 空 |
| `notify_umos` | 推送目标 UMO 字符串列表，可多个 | `[]` |
| `notify_on_change_only` | 仅当地址变化时推送到 QQ | 开 |
| `notify_on_manual_test` | 识别为手动测试时即使地址没变也推 | 开 |
| `allow_query_all` | 所有人可 `/stun` 查询；关闭后仅管理员 | 开 |
| `allow_delete_all` | 所有人可 `/stun删除`；默认仅管理员 | 关 |
| `message_template` | 推送文案模板 | 见配置页 |

## 命令

| 命令 | 别名 | 谁能用 | 作用 |
| --- | --- | --- | --- |
| `/stun` | `/穿透` | 默认所有人，可改成仅管理员 | 列出全部规则当前地址 |
| `/stun 规则名` | `/穿透 规则名` | 同上 | 查单条 |
| `/stun绑定` | `/穿透绑定` | 仅管理员 | 把当前会话 UMO 加入推送列表并回显 |
| `/stun解绑` | `/穿透解绑` | 仅管理员 | 从推送列表移除当前会话 |
| `/stun删除 规则名` | `/穿透删除` `/stun删` | 默认仅管理员 | 删除一条已保存记录 |
| `/stun删除 1` | 同上 | 默认仅管理员 | 按 `/stun` 列表中的序号删除 |
| `/stun 帮助` | | 同查询权限 | 用法说明 |

## Lucky 侧填写

| Lucky 项 | 填什么 |
| --- | --- |
| 接口地址 | `http://<AstrBot内网IP>:18765/lucky/stun` |
| 请求方法 | `POST` |
| 请求头 | 见下方 |
| 请求体 | 见下方 JSON |
| 成功字符串 | `"success": true` |

**请求头：**

```text
Content-Type: application/json
Authorization: Bearer 你的token
```

未配置 `webhook_token` 时，可以只留 `Content-Type: application/json`。

**请求体示例：**

```json
{
  "ruleName": "#{ruleName}",
  "ipAddr": "#{ipAddr}",
  "port": "#{port}",
  "time": "#{time}"
}
```

插件 HTTP 成功时返回：

```json
{"success": true, "message": "notified"}
```

### GET 写法

接口地址示例：

```text
http://192.168.1.10:18765/lucky/stun?ruleName=#{ruleName}&ipAddr=#{ipAddr}&port=#{port}&time=#{time}&token=你的token
```

请求方法选 `GET`，请求体可留空。

## 持久化位置

| 内容 | 路径 |
| --- | --- |
| 插件 WebUI 配置 | `AstrBot/data/config/astrbot_plugin_lucky_stun_config.json` |
| 各规则最新地址 | `AstrBot/data/plugin_data/astrbot_plugin_lucky_stun/records.json` |
| 绑定的 UMO | `AstrBot/data/plugin_data/astrbot_plugin_lucky_stun/notify_umos.json` |

`/stun绑定` 会同时写入 data 目录和 WebUI 的 `notify_umos`。

## 许可证

本插件采用 [AGPL-3.0](LICENSE) 许可证。
