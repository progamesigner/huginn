# Models and media tools

This page covers the `providers` section, how a model is named everywhere else in the config, and the tools that make images and speech. An agent's ordered `use` chain, which can mix API models with runner executors, is described in [Agents that run on a runner](runs.md#agents-that-run-on-a-runner).

## Model references

Every chat or decision model reference uses `provider/model`: the prefix names a configured provider, and the remainder names the model. Huginn splits at the first slash, so `bifrost/openai/gpt-5.6-sol` selects provider `bifrost` and model `openai/gpt-5.6-sol`. This applies to defaults, agent `use` chains and profiles, subagent definitions, routers, and router shadows. Decision routers and shadows require a decision provider; chat models require an LLM provider. Bare model names and separate `provider` fields are rejected. An agent without `use` answers with `defaults.model`.

HTTP clients can [choose a model and effort for one reply](http-api.md#choosing-a-model-and-effort).

## Agent reasoning effort

Omit `agents.<name>.effort` to keep the API default. Huginn then sends no effort or thinking setting. Setting `effort: none` explicitly sends `none` to an OpenAI-compatible API that accepts it.

```yaml
version: 2
agents:
  scout:
    description: Research assistant
    instructions: Summarize the evidence.
    effort: medium
```

The level applies to every API call in the agent's own loop, including calls after tool results and attempts with fallback models. Runner executors, routers and separate subagent definitions keep their own defaults.

| Adapter | Accepted settings | What Huginn sends |
| --- | --- | --- |
| [OpenAI](https://developers.openai.com/api/docs/guides/reasoning) | `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max` | `reasoning.effort` |
| [Anthropic](https://platform.claude.com/docs/en/build-with-claude/effort) | `low`, `medium`, `high`, `xhigh`, `max` | Adaptive thinking and `output_config.effort` |
| Gemini 2.5 | `low`, `medium`, `high` | A thinking budget of 1,024, 8,192 or 24,576 tokens, respectively |
| [Other Gemini models](https://ai.google.dev/gemini-api/docs/thinking) | `minimal`, `low`, `medium`, `high`, `xhigh` | `thinking_level` in uppercase |

Huginn checks the setting against each API adapter in the agent's `use` chain, or the adapter for `defaults.model` when the agent omits `use`. Individual models and gateways can accept fewer levels. Check the models you use before choosing a level. If the API rejects it, Huginn does not silently substitute a different level.

## LLM providers

A provider has an `adapter` (`openai`, `anthropic` or `gemini`), an `api_key`, and optionally a `base_url` for a gateway that speaks the same protocol. Each adapter's SDK is an optional extra: the container image installs all of them, and a local install needs `huginn[openai]`, `huginn[anthropic]` or `huginn[gemini]`. `uv sync` in a checkout installs every extra.

`models` is optional. Omit it to accept any model name; include a list or mapping to restrict the provider to those names. An empty list or mapping allows no models.

Capabilities follow the model name, after removing a leading gateway vendor segment: Claude models support vision, PDF documents and explicit cache breakpoints; GPT-4o, GPT-4.1, GPT-5, o3, o4 and Gemini models support vision and PDF documents. Unknown model names have no capabilities unless overridden. Startup summaries list declared or referenced unknown chat models that have no overrides.

A `models` mapping overrides individual capabilities, while omitted fields keep catalog defaults:

```yaml
models:
  anthropic/claude-sonnet-5: {cache: false}
  custom-model: {vision: true, documents: true}
```

### Gemini

Native Gemini uses `adapter: gemini` and the Google GenAI SDK. It supports streamed text, images and PDF inputs, function calls, structured output and thinking. Signed response parts are kept unchanged while the agent executes tools and returned on its next model call. Gemini uses implicit context caching; Huginn does not create explicit cache resources or translate `cache_control` markers into Google cache entries.

## Decision providers

A decision provider answers agent routing with a structured judgement instead of generated text. It sits in `providers` with `type: decision`, an `adapter` (`bifrost`, `openai`, `typesafe` or `gemini`), an `api_key` and a `models` list. The commented block at the end of `huginn.example.yaml` shows one, together with the router settings that use it.

The `gemini` adapter calls the Gemini Decisions API with choice questions and text state. It uses REST and needs no SDK.

## Image, speech and transcription models

Image and speech tools and top-level `transcription` accept `model: provider/model`. They inherit the LLM provider's API key, adapter (`openai` or `gemini`) and base URL; the provider's `models` allow-list applies only to chat models. Media clients add their own API version path, so an inherited trailing `/v1` (OpenAI) or `/v1beta` (Gemini) is removed before that path is added. A provider without `base_url` uses the vendor default. Do not combine this form with `api_key`, `base_url`, or `vendor` (`kind` for transcription).

The explicit form with a bare model name and its own API key still works, including ElevenLabs transcription with `kind: elevenlabs`.

### Gemini media

Set `model: google/MODEL` on an `images` or `speech` tool, where `google` names a provider with `adapter: gemini`, to use native media generation through `generateContent`. The tools inherit the provider's endpoint and use Google's API host when it has no `base_url`.

- The image sizes select aspect ratios (1:1, 3:2 or 2:3), not exact pixel dimensions. Gemini ignores image `quality` with a configuration warning.
- Speech accepts a Google voice name, supports `format: opus`, and converts mono 16-bit PCM or WAV to ogg/opus using `opusenc` from opus-tools. Gemini speech configuration fails at startup if `opusenc` is missing.

The Docker image installs Debian's `opus-tools` package and its dependencies; their license files live under `/usr/share/doc/<package>/copyright`. Local installs need `opus-tools` (`apt-get install opus-tools` on Debian or Ubuntu, or `brew install opus-tools` on macOS), with `opusenc` on `PATH`. See the commented examples in `huginn.example.yaml`.

### OpenAI speech

OpenAI speech uses the audio speech endpoint by default. OpenAI shuts down `gpt-4o-mini-tts`, `tts-1` and `tts-1-hd` on 2027-01-06, and their replacement `gpt-realtime-2.1-mini` works only over the Realtime API. Set `transport: realtime` on the `speech` tool to use it:

```yaml
narrator:
  kind: speech
  model: openai/gpt-realtime-2.1-mini
  transport: realtime
  voice: alloy
```

Huginn then opens a WebSocket to the Realtime endpoint under the same base URL, so a gateway in front of OpenAI must allow WebSocket upgrades. This transport supports only `format: opus` and needs `opusenc` from opus-tools, which Huginn checks for on `PATH` at startup. The voices are `alloy`, `ash`, `ballad`, `coral`, `echo`, `sage`, `shimmer`, `verse`, `marin` and `cedar`.

A Realtime model can change the words it reads, so Huginn compares the returned transcript with the text. Punctuation, case and number formatting do not count as differences, in Traditional Chinese or English. A decimal point, minus sign, percent sign or boundary between two numbers does count. A reading passes when its numbers match, at most 10% of its words or Chinese characters differ, and no more than four in a row differ. Huginn logs the number of differences without the text. If a reading fails, Huginn tries once more on a new connection, and a second failure is a tool error, so the agent can answer in writing. The agent's `tool_timeout` (60 seconds by default) covers both attempts.
