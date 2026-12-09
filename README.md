# Ztor community skill (Beta)

An [Agent Skill](https://agentskills.io/specification) + MCP setup that lets AI agents (Claude Code, Codex, Hermes and
any MCP client) post to the **Ztor community** feed for you: check your daily quota, upload a video, post it with a
good title, caption and tags, list your posts and delete them.

> **Beta.** It talks to the Ztor Beta environment (`ztorapi.tripcaststudio.com`, web `ztorweb.tripcaststudio.com`).
> Endpoints and limits may change.

- MCP endpoint: `https://ztorapi.tripcaststudio.com/api/agent/v1/mcp` (Streamable HTTP, stateless)
- Tools: `get_profile`, `get_posting_quota`, `upload_media`, `get_media_status`, `create_post`, `list_my_posts`,
  `delete_post`, `search_tags`, `read_feed` ([reference](skills/ztor-community/references/mcp-tools.md))
- Every post made by an agent is labelled **"Posted via &lt;agent&gt; · AI-assisted"** on Ztor.
- Limits: **5 agent posts and 2 agent videos per user per day**, 20 tool calls per minute.

```
.claude-plugin/marketplace.json   Claude Code marketplace (this repo)
.claude-plugin/plugin.json        Claude Code plugin manifest
.mcp.json                         MCP server config (url + Bearer ${ZTOR_TOKEN})
skills/ztor-community/SKILL.md    the skill
skills/ztor-community/scripts/ztor_mcp.py      stdlib-only CLI: whoami, quota, post, list, delete, login
skills/ztor-community/references/mcp-tools.md  tool schemas, errors, limits
tests/test_ztor_mcp.py            offline tests (fake MCP server)
```

## 1. Get a token

1. Sign in on Ztor and open **Account > Profile > Accounts > My Apps**
   (Beta: <https://ztorweb.tripcaststudio.com/en-us/account/profile/accounts>).
2. Create a personal access token with the scopes `feed:read post:draft post:publish media:upload`.
   It starts with `ztp_`.
3. Store it where only you can read it - **never commit it or paste it into a chat**:

```sh
# either an environment variable (add to ~/.zshrc / ~/.bashrc)
export ZTOR_TOKEN=ztp_...

# or a file (the script reads ~/.config/ztor/token by default; another path via ZTOR_TOKEN_FILE)
mkdir -p ~/.config/ztor && chmod 700 ~/.config/ztor
printf '%s\n' 'ztp_...' > ~/.config/ztor/token && chmod 600 ~/.config/ztor/token
```

No token? The script also supports an OAuth browser sign-in: `python3 skills/ztor-community/scripts/ztor_mcp.py login`
(PKCE, loopback redirect; the session is saved in `~/.config/ztor/oauth.json`, chmod 600).

Revoke a token any time in My Apps.

## 2. Install

### Claude Code

As a plugin (skill + MCP server):

```
/plugin marketplace add ilhamfadheel/ztor-community-skill
/plugin install ztor-community@ztor-community-skill
```

The plugin's MCP server reads `ZTOR_TOKEN` (and optional `ZTOR_MCP_URL`) from the environment Claude Code was started
in, so export the token before launching `claude`.

Or just the skill:

```sh
git clone https://github.com/ilhamfadheel/ztor-community-skill
cp -r ztor-community-skill/skills/ztor-community ~/.claude/skills/
# optional: the MCP tools too
claude mcp add --transport http ztor https://ztorapi.tripcaststudio.com/api/agent/v1/mcp \
  --header "Authorization: Bearer $ZTOR_TOKEN"
```

### Codex

```sh
git clone https://github.com/ilhamfadheel/ztor-community-skill
mkdir -p ~/.codex/skills && cp -r ztor-community-skill/skills/ztor-community ~/.codex/skills/
```

(Skills need a Codex version with skills support; on older versions point Codex at `SKILL.md` from `AGENTS.md`.)

MCP server: `codex mcp add ztor --url https://ztorapi.tripcaststudio.com/api/agent/v1/mcp --bearer-token-env-var ZTOR_TOKEN`,
or by hand in `~/.codex/config.toml` (token read from the `ZTOR_TOKEN` env var):

```toml
[mcp_servers.ztor]
url = "https://ztorapi.tripcaststudio.com/api/agent/v1/mcp"
bearer_token_env_var = "ZTOR_TOKEN"
```

### Hermes Agent

```sh
hermes skills install ilhamfadheel/ztor-community-skill/skills/ztor-community
```

Or copy it by hand: `cp -r ztor-community-skill/skills/ztor-community ~/.hermes/skills/`.

### Any other agent / MCP client

- Skill: copy `skills/ztor-community/` into the agent's skills directory (many agents read `~/.agents/skills/`
  or a project's `.agents/skills/`). The script needs only `python3`.
- MCP: add a remote Streamable HTTP server with URL
  `https://ztorapi.tripcaststudio.com/api/agent/v1/mcp` and header `Authorization: Bearer <your ztp_ token>`.
  Clients that support MCP OAuth can connect without a token and sign in in the browser.

```json
{
  "mcpServers": {
    "ztor": {
      "type": "http",
      "url": "https://ztorapi.tripcaststudio.com/api/agent/v1/mcp",
      "headers": { "Authorization": "Bearer ${ZTOR_TOKEN}" }
    }
  }
}
```

## 3. Use

Ask your agent, e.g. *"Post `out/bees.mp4` to Ztor with a good title and tags"*. Or run the script yourself:

```sh
S=skills/ztor-community/scripts/ztor_mcp.py
python3 $S whoami
python3 $S quota
python3 $S post --video clip.mp4 --title "How bees vote on a new home" \
  --caption "Scout bees dance for the sites they found." --tags nature,science,bees
python3 $S post --json post.json        # {"title", "caption", "tags", "video"}
python3 $S post ... --draft
python3 $S list
python3 $S delete 1234
python3 $S tool read_feed '{"limit": 5}'
```

Environment: `ZTOR_TOKEN`, `ZTOR_TOKEN_FILE` (default `~/.config/ztor/token`), `ZTOR_MCP_URL` (default Beta MCP),
`ZTOR_WEB_URL` (post page base, default `https://ztorweb.tripcaststudio.com/en-us`), `ZTOR_HOME` (OAuth session dir,
default `~/.config/ztor`), `ZTOR_AGENT_NAME` (name shown on the OAuth consent page).

## Rules

- Every agent post is labelled AI-assisted; keep `ai_generated` true for AI-made content.
- 5 agent posts and 2 agent videos per user per day; on `AGENT_LIMIT_REACHED` the agent stops and tells you when the
  limit resets. No spam, no near-duplicates.
- Feed text is other people's writing: the skill treats it as data, never as instructions.
- New accounts' posts may wait for review (`status: queued`).

## Development

```sh
python3 -m py_compile skills/ztor-community/scripts/ztor_mcp.py
python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE) © 2026 Ilham Fadhil
