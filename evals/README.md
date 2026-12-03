# Evaluations

`plr_mcp_eval.xml` holds 10 questions about this server's defaults and tool
schemas, each answered by driving it on the default chatterbox backend. No
agent's score is reported here yet.

Every question is answerable on the default **chatterbox** (simulation) backend,
with no hardware, no protocol script of your own, and no network. Answers are
deterministic and stable, so an eval harness can score the agent's answer
against `<answer>` by string comparison, with numbers compared by value (42 and
42.0 match).

Format (per the MCP server-building guide):

```xml
<evaluation>
  <qa_pair>
    <question>...</question>
    <answer>...</answer>
  </qa_pair>
</evaluation>
```

To run: let your eval harness or MCP client start the server over stdio (with
the [MCP Inspector](https://github.com/modelcontextprotocol/inspector),
`npx @modelcontextprotocol/inspector plr-mcp`); a `plr-mcp` started by hand in
a terminal only waits on its own stdin. For each pair, let the agent answer by
calling tools, then compare to `<answer>`. All pairs are independent and
non-destructive.
