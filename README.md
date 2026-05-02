# Image-2 生图

调用 OpenAI 兼容 `/v1/images` Images API（默认模型 `gpt-image-2`）生成或编辑图片，并直接发送到当前 AstrBot 会话。

> 适配 OpenAI 兼容的 `/images/generations` 与 `/images/edits` 接口；可配合 CLIProxyAPI 的 Codex 画图通道使用。

## 简介

`astrbot_plugin_image2_gen` 是一个 AstrBot 图片生成插件。用户可以通过指令输入提示词生成图片，也可以附带或引用一张图片进行改图。插件还提供 LLM 工具，让模型在自然语言对话中按需发起图片生成任务。

## 功能

- 文本生图：调用 `{base_url}/images/generations`。
- 参考图改图：消息中附图或引用图时，调用 `{base_url}/images/edits`。
- LLM 工具：注册 `image2_generate`，支持模型主动调用生图。
- 后台生成：LLM 工具触发的生成任务会在后台执行，完成后自动发送图片。
- 图片提取：支持从当前消息链和引用消息中提取第一张图片作为参考图。
- 结果保存：接口返回的 base64 图片会保存到插件数据目录后再发送。

## 安装

将插件目录放入 AstrBot 插件目录：

```bash
cd /root/AstrBot/data/plugins
git clone https://github.com/SGSxingchen/astrbot_plugin_image2_gen.git
```

安装依赖：

```bash
pip install -r requirements.txt
```

然后在 AstrBot 管理面板中启用插件，并填写插件配置。

## 配置

在 AstrBot 插件配置面板中配置以下字段：

| 字段 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `api_key` | string | `""` | OpenAI 兼容服务的 API Key。留空时依次读取环境变量 `IMAGE2_API_KEY`、`OPENAI_API_KEY`。 |
| `base_url` | string | `https://api.openai.com/v1` | OpenAI 兼容 API Base URL，需填写到 `/v1`。 |
| `model` | string | `gpt-image-2` | 图片生成模型名称。 |
| `timeout` | int | `180` | 单次 HTTP 请求总超时时间，单位秒。 |
| `msg_generating` | string | `收到啦，希娅开始画图了，可能要等一小会儿嘛...` | `/image2` 普通生图等待提示，留空则不发送。 |
| `msg_editing` | string | `收到啦，希娅开始改图了，可能要等一小会儿嘛...` | `/image2` 带参考图改图等待提示，留空则不发送。 |
| `msg_tool_dispatched` | string | 见 `_conf_schema.json` | LLM 工具派发后台任务后返回给 LLM 的回执，可使用 `{ref_note}`。 |
| `msg_tool_ref_note` | string | `（基于参考图改图）` | LLM 工具带参考图时插入 `{ref_note}` 的文本。 |
| `msg_generate_failed` | string | `生成失败了呀：{error}` | 生成失败时的提示语，可使用 `{error}`。 |

CLIProxyAPI 示例：

```text
base_url = http://127.0.0.1:8317/v1
model = gpt-image-2
```

## 指令

| 指令 | 说明 |
| --- | --- |
| `/image2 <prompt>` | 根据提示词生成图片；附图或引用图时自动改图。 |
| `/生图2 <prompt>` | `/image2` 的别名。 |
| `/画图2 <prompt>` | `/image2` 的别名。 |
| `/i2 <prompt>` | `/image2` 的别名。 |
| `/image2_config` | 查看当前配置摘要，API Key 会脱敏显示。 |
| `/生图2配置` | `/image2_config` 的别名。 |

示例：

```text
/image2 一只白猫坐在月亮上，柔和月光，水彩风格
```

## LLM 工具

插件注册以下 LLM 工具：

```text
image2_generate(prompt: str, image_url: str = "")
```

参数：

- `prompt`：图片描述，可包含画面、风格、构图、光影等信息。
- `image_url`：可选参考图，支持 `http(s)://`、`data:image/...;base64,...` 或本机文件路径。留空时插件会尝试从当前消息中提取图片。

工具调用后会立即返回派发回执给 LLM，实际图片生成在后台完成，完成后由插件主动发送到当前会话。

## 工作流程

```text
无参考图 → POST {base_url}/images/generations  {model, prompt}
有参考图 → POST {base_url}/images/edits        {model, prompt, images:[{image_url}]}
```

插件会从接口响应中提取图片 base64 数据，兼容以下常见结构：

- `data[0].b64_json`
- `output[*].result`
- `output[*].b64_json`
- `output[*].content[*].b64_json`
- `output[*].content[*].image_base64`

## 数据保存位置

生成结果保存到 AstrBot 插件数据目录：

```text
data/plugin_data/astrbot_plugin_image2_gen/images/image2_<timestamp>.png
```

随后通过 AstrBot 的 `event.image_result(path)` 发送。

## 注意事项

- 使用前必须配置 `api_key`，或设置 `IMAGE2_API_KEY` / `OPENAI_API_KEY` 环境变量。
- `base_url` 需要是 OpenAI 兼容 Images API 的 `/v1` 基础地址。
- 当前一次只提取消息链中的第一张图片作为参考图。
- 参考图支持远程 URL、data URL、本地路径和 AstrBot 可转换的消息图片。
- 如果后端不支持 `/images/generations` 或 `/images/edits`，生成会失败。
- LLM 工具生成耗时较长时，插件会在后台继续执行并在完成后发送图片。

## 更新日志

### 1.2.0

- 支持 `/image2` 文本生图和附图/引用图改图。
- 支持 `image2_generate` LLM 工具后台派发生图。
- 支持自定义等待提示、工具回执和失败提示。
- 支持 OpenAI 兼容 Images API 返回结构的 base64 图片提取。

## License

本项目基于 [MIT License](LICENSE) 开源。
