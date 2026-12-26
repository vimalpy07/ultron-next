# Architecture

```mermaid
flowchart LR
  W[Desktop window<br/>or terminal] -->|private token, this computer only| A[Local FastAPI server]
  V[Windows speech] --- W
  S[Approved screen picture] --- W
  A --> D[(SQLite<br/>notes, reminders)]
  A --> G{Local-model check}
  W -.->|picture| G
  G -->|approved| O[Ollama<br/>127.0.0.1:11434]
  G -->|anything unexpected| X[Refused]
  A -.->|only if you turn it on| C[Google Gemini]
```

Starting the app starts the server on a free port with a new random token, so nothing outside the app can use it. The window never works on the database directly.

## Main parts

All in `ultron_next/`.

| Part | Files |
|---|---|
| Window, tray, start-up | `desktop.py`, `desktop_session.py`, `windows_desktop.py` |
| Server and input checks | `api.py`, `contracts.py`, `config.py` |
| What each side may do | `policy.py` |
| Storage, notes, backups | `store.py`, `memory.py`, `knowledge.py`, `personal.py`, `continuity.py`, `backups.py` |
| Understanding a request | `interaction.py`, `planning.py`, `orchestration.py` |
| Check-ins and focus | `initiative.py`, `checkin_context.py`, `awareness.py` |
| Requests to a model | `gateway.py`, `ollama_transport.py`, `response_reliability.py` |
| Local-model check | `ollama_privacy.py`, `ollama_runtime.py`, `model_integrity.py`, `inference_privacy.py` |
| Voice | `voice.py`, `speech.py`, `speech.ps1`, `offline_asr.py` |
| Screen help | `screen_review.py`, `screen_vision.py`, `screen_discussion.py` |

## Decisions worth knowing

**The model proposes, the program decides.** For a request such as "focus for 20 minutes and remind me to stretch", the model may return a plan as data. The app checks it against a fixed shape and asks you before acting. Text from the model is never run as a command.

**The scheduler cannot call a model.** It has one permission: deliver a reminder.

**Local means checked, not assumed.** Before each request the app confirms that one program listens on Ollama's port, that it belongs to your Windows account, that its fingerprint and the model's match your approval, that the model files on disk are intact, and that Ollama's cloud is off. It checks again just before sending. File results are reused for up to a minute if nothing changed.

**A picture is used once.** Screen help shows the picture, waits for approval and sends it only to the local model. The picture is not saved. Follow-up questions use the text of the earlier answer.

**Memory is what you wrote.** Notes come from you. Optional conversation memory, off by default, keeps short excerpts of your own messages, never the assistant's.

## Tests

`run_tests.py` runs every `test_*.py` in the main folder. `isolated_test_env.py` is loaded first: it uses a temporary database and stops any test that tries to reach the network or another database.
