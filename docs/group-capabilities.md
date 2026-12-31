# Tools and runners in group discussions

By default, each speaker answers with a model alone. To give a speaker access to a shared resource, set `group` on that agent in `huginn.yaml`. The grant applies to every group where the agent joins a discussion or answers a broadcast. A single-agent reply does not use these grants.

Check who can start a discussion before enabling a grant. In a manually listed Telegram group, any sender who can trigger a discussion can use these resources through a speaker. Use [verified groups](telegram.md#verified-groups) to limit that access. People and bots outside Huginn may see public answers.

Use a separate agent for each set of resources that people may share. Keep its instructions suitable for everyone in those groups. HTTP rejects agents with private tools, MCP servers, assets, hooks, subagent definitions or executors in `use`. Telegram can still include a bot with private tools as a model-only speaker. Huginn rejects a configuration that combines those private capabilities with group grants.

## Configure speakers

This example assumes a model in `defaults.model`. The researcher can fetch public pages and search a shared catalog. The reviewer sends each contribution to a dedicated runner.

```yaml
version: 2
tools:
  public_page:
    kind: fetch

mcp_servers:
  catalog:
    transport: http
    url: https://catalog.example.com/mcp
    allow: [search]

runners:
  board:
    token: ${BOARD_RUNNER_TOKEN}

agents:
  researcher:
    description: Looks up public information.
    instructions: Cite the pages you use.
    group:
      tools: [public_page]
      mcp: {catalog: [search]}
  reviewer:
    description: Checks the proposed answer.
    instructions: Check the evidence and flag uncertainties.
    group:
      runner: {executor: board/codex/public}
```

- `group.tools` names entries under `tools` of kind `fetch` or `websearch`. For web search, configure a key intended for shared use. The service receives the query and can charge that key.
- `group.mcp` lists exact methods per configured server. Use a server that exposes only shared data. Huginn rejects authentication, URL credentials or query strings, bindings, injections, delegated methods and methods outside a nonempty server allowlist. Huginn cannot tell whether an endpoint has private data behind it.
- `group.runner` selects one executor and an optional `model`. Keep the agent's regular model for transcript preparation and single replies. A runner speaker cannot also have group tools or MCP methods.

## What leaves the group

A tool receives the arguments the model supplies. Huginn gives it no personal account, bindings, memory scope, agent variables or file grants. Dynamic tools and hooks stay out of the discussion. Tool results go back to the calling speaker, whose answer can quote them.

For HTTP discussions the API key must allow every selected executor in `runs.executors`. A changed runner assignment invalidates a queued request. Telegram discussions use the enrolled bots’ configured grants.

The runner receives the speaker's instructions and the visible text, including earlier contributions. Each contribution gets a fresh workspace key, no resumed session, no input files and no borrowed Huginn tools. The runner returns text. Use an isolated runner account without personal files or credentials. Huginn cannot restrict the host's own tools or environment.

The shortest speaker timeout bounds the discussion. Each model contribution uses at most `max_iterations` completions and one fewer tool calls. Discovery and individual calls use `tool_timeout`. A runner gets one attempt. Cancellation stops waiting and requests cancellation of the runner. A failed tool or MCP call ends the discussion. Remaining speakers and the summary are skipped. Earlier public contributions remain visible. Cancelling cannot undo a request that an external service has already received.
