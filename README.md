# TwinBI

Ask a question about the chart you are looking at, then change the chart selection and ask “And here?” TwinBI connects a Superset dashboard to a chat session and cites the chart rows it used. This branch includes a synthetic Mini ERP dataset, so you can try the demo before connecting a company database.

## Install and open the demo

These instructions target a local Mac with Docker Desktop. You will need Git, Python 3, curl, Docker Compose v2, and `llama-server` from llama.cpp. Docker builds the web and API dependencies. Allow time and disk space for the initial image and model downloads.

1. Start Docker Desktop. In a terminal, check that the engine is running and install llama.cpp if needed.

   ```bash
   docker info
   docker compose version
   python3 --version
   brew install llama.cpp
   llama-server --version
   ```

2. Clone the demo branch and open its directory.

   ```bash
   git clone --branch demo/workspace-share https://github.com/simonjisu/TwinBI.git
   cd TwinBI
   ```

3. On a **fresh local installation**, choose one of the commands below. Use the first command to try TwinBI with the default model. Use the second if you have the GGUF used for the verified English conversation.

   | Model | First-run command |
   | --- | --- |
   | Default · downloads a checksum-verified Qwen2.5 0.5B GGUF (about 491 MB) | `./scripts/runtime.sh --demo` |
   | Tested with the two English questions below · Inkling-2-Mini-IQ4_NL | `TWINBI_AGENT_MODEL_PATH="/absolute/path/to/Inkling-2-Mini-IQ4_NL.gguf" ./scripts/runtime.sh --demo` |

   Replace the example model path with an actual local file. Use a free model port for your first run. If another model already occupies the default port (11434), prefix the chosen command with `TWINBI_AGENT_PORT=11435` and use the same port on later starts. A server already serving the expected model alias can be reused.

   The script creates private credentials in `runtime/.env`, starts a local model and one Compose project, initializes the sample databases, registers the dashboard and prints the browser URL. The full installation includes the Odoo fixtures used by the other workflows. The default web port is 5173 and the Odoo fixture port is 18069. Use this installation path with empty demo volumes. For an existing installation, use the restart instructions below.

4. Open [TwinBI in English](http://localhost:5173/chat/?lang=en&chat_mode=resolver), or use the URL printed by the script if you changed the port. The gateway creates a browser session automatically. Choose **Mini ERP v1** under **Dashboard to follow** and **Context Resolver** under **Chat mode**. The language switch at the top also supports Korean.

## Try the Seoul → Busan conversation

Use the same browser tab for all four steps. The **Dashboard** is on the left, **Chat** is on the right, and **Metadata** beneath the chat shows the selection and evidence available to the assistant.

1. Open **Region ranking** in the dashboard. Click the **Seoul** slice of **Revenue by region**. Check that Metadata shows **Seoul** and that the category table has updated.
2. Send **“Which category brings in the most revenue here, and what share of the total does it account for?”** Press Enter or click the arrow. In the sample data, Software leads with **850 of 1,370 KRW (62.04%)**. Click **[1]** in the answer to see the Software and Hardware rows behind that total.
3. Click the Seoul slice again to clear it, then click **Busan**. Wait until Metadata shows **Busan** and the table shows three categories.
4. In the same chat, send **“And here?”**. Software still leads, with **500 of 940 KRW (53.19%)**. Open **[1]** to check the denominator against Software (500), Hardware (260), and Services (180).

The model interprets the question. The server calculates the share from the selected region’s chart evidence and supplies the citation. The figures above are fixture values. The English conversation was verified using Inkling, and model selection can differ with the default Qwen model.

## Stop and resume

Run these commands from the same checkout. Stopping services keeps the sample database and your saved sessions.

```bash
docker compose --env-file runtime/.env -f runtime/compose.yaml stop
./scripts/agent.sh stop
```

To resume, start the same model (set the same model path and port again if you chose custom values), then start the existing containers and reopen the chat URL.

```bash
./scripts/agent.sh start
docker compose --env-file runtime/.env -f runtime/compose.yaml start
```

## If the first question does not work

| What you see | What to check |
| --- | --- |
| The app has not opened yet | Wait for the first-run URL. Check service state with `docker compose --env-file runtime/.env -f runtime/compose.yaml ps -a`. |
| A localhost port is already in use on first install | Set `TWINBI_INITIAL_WEB_PORT=15173` or `TWINBI_INITIAL_ODOO_COST_PORT=28069` on the first-run command. These initial values apply when the script creates `runtime/.env`. |
| The model is unavailable | Run `./scripts/agent.sh status` using the same model port. Check `runtime/.agent/server.log` if startup failed. |
| Chat asks for clarification or more evidence | Check the selected dashboard, chat mode, and region in Metadata. Wait for the category table to refresh, then send the first question again. Send “And here?” after a successful first answer. |

The gateway is designed for localhost development. Keep the generated `runtime/.env`, model files, and database volumes on your machine. For the earlier research prototype and experiments, see the [main branch](https://github.com/simonjisu/TwinBI/tree/main).
