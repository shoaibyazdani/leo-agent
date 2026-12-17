<div align="center">

# 🐶 LEO

**A personal AI agent you can run on your laptop or VPS.**

Built and maintained by [Shoaib Yazdani](https://github.com/shoaibyazdani).

Give LEO a task and approve sensitive steps right in the chat.<br>
Work from your terminal, browser, desktop app, or phone.

[**Install**](#quick-install) · [**Try it**](#your-first-task) · [**Telegram**](#use-leo-from-your-phone) · [**Setup**](docs/SETUP.md)

[`Python 3.11+`](pyproject.toml) · [`MIT`](LICENSE) · [`Test runs`](https://github.com/shoaibyazdani/leo-agent/actions/workflows/tests.yml)

</div>

![LEO web dashboard showing a release checklist and an inline request to approve a test command](docs/gallery/leo-chat.png)

<p align="center"><em>Sample conversation in the WebUI. Review the exact command before you approve it.</em></p>

## Quick Install

Pick your platform. The installer starts `leo onboard`, where you choose a model provider and the channels you want to use.

**macOS or Linux**

```sh
curl -fsSL https://raw.githubusercontent.com/shoaibyazdani/leo-agent/main/install.sh | sh
```

**Windows PowerShell**

```powershell
irm https://raw.githubusercontent.com/shoaibyazdani/leo-agent/main/install.ps1 | iex
```

These commands download and run the installer. You can [review the shell script](install.sh), [review the PowerShell script](install.ps1), or [install from source](docs/SETUP.md#install-from-source).

<details>
<summary>What gets installed? Where do my keys go?</summary>

The installer verifies the pinned `uv` download with SHA-256 and uses it to set up Python 3.12 in a private environment. It can also use an existing Python 3.11+ installation.

The wizard saves settings in `leo.yaml` and keys in `~/.config/leo/env` (mode `0600` on Unix). Run `leo doctor` to check the installation or `leo onboard` to repeat setup.

</details>

## Your first task

Run `leo chat` and give LEO a small task. You can try this one without connecting any other apps.

> Turn these notes into a launch checklist. Group the work by owner and flag anything missing a deadline. Sara owns the demo on Thursday. Ali needs to test sign-in. I’ll send the release notes on Friday.

For tasks that use tools, review any approval requests right in the conversation. You can also open **Approvals** to see requests from other chats.

| Where you want to work | How to start |
| --- | --- |
| Terminal | Run `leo chat` or `leo tui`. Type `/help` to explore. |
| Web browser | Run `leo serve`, then open [the local dashboard](http://127.0.0.1:8765). |
| Desktop | Follow the [desktop app setup](desktop/README.md) from a checkout. |
| Phone | Connect [Telegram](#use-leo-from-your-phone) or [WhatsApp](docs/SETUP.md#whatsapp-device-linking-and-chat-opt-in). |

## What else can LEO do?

| Try asking | What LEO uses |
| --- | --- |
| “Every Monday at 9 AM, remind me to review open issues.” | [Scheduled tasks](docs/SCHEDULES.md) with a review step before activation. |
| “Remember that I prefer short release notes with a separate section for breaking changes.” | [Memory and personal preferences](docs/SETUP.md#agent-persona) stored on your host. |
| “Ask a coding agent to investigate the failure and a QA agent to suggest a regression test.” | [Specialist agents](LEO_ARCHITECTURE.md) with their own tools and permissions. |

## Use LEO from your phone

Running LEO on a VPS? Once Telegram is connected, you can chat, choose a model, and approve requests from your phone.

1. Choose Telegram during `leo onboard`, or open **Integrations → Telegram → Configure** in the dashboard.
2. Enter your bot token and allow only trusted Telegram user IDs. Choose polling if you don't have a public webhook.
3. Keep LEO running on the host. Open a private chat with your bot and send `/help`.

**Using a ChatGPT plan?** Send `/chatgpt login` in the owner's private chat. Follow the [device sign-in guide](docs/SETUP.md#telegram-and-headless-vps-login), then choose a model with `/chatgpt models`. Anyone who can use the shared default can consume plan usage.

For other providers, run `leo model presets` or see [model configuration](docs/SETUP.md#model-configuration). Check the [channel matrix](LEO_INTEGRATIONS.md#channel-matrix-2026-11-18) for supported features and credentials.

## Everyday commands

| In chat | What happens |
| --- | --- |
| `/new` | Start a fresh conversation. |
| `/model status` | Check the current default model. |
| `/model` | Browse available models. |
| `/reasoning` | Adjust reasoning effort and display settings where supported. |
| `/update` | Check for updates without installing anything. |
| `/update apply` | Request installation and restart on a Git checkout. |
| `/update status` | Check the latest update receipt. |
| `/tasks receipt <id>` | One consistent task receipt: outcome, evidence, elapsed time, usage (or an explicit unknown), unresolved actions and authorized memory references. |

On Telegram, approve the update card to continue. LEO reports progress in chat. See [updates and recovery](docs/UPDATE.md) for other installation methods.

## Safety

LEO runs with your operating system permissions. Shell commands can change files on the host. Review requests before approving them and use a container for untrusted work.

The dashboard listens on `127.0.0.1` by default. Keep it private. A network bind requires `LEO_API_TOKEN`. Model requests can leave your host when you use a remote provider.

[Approval and shell settings](docs/SETUP.md#safety) · [Security guide](LEO_SECURITY.md) · [Known limitations](LEO_KNOWN_ISSUES.md)

## Explore the project

- **Using LEO** · [Setup](docs/SETUP.md) · [Storage and recovery](docs/STORAGE.md) · [Terminal shortcuts](docs/TUI.md) · [Reasoning](docs/REASONING.md) · [Integrations](LEO_INTEGRATIONS.md)
- **Development** · [Architecture](LEO_ARCHITECTURE.md) · [Engineering decisions](LEO_DECISIONS.md) · [Dashboard design](docs/SETUP.md#design-system) · [Running tests](docs/TESTING.md)
- **Project** · [Status](STATUS.md) · [Report an issue](https://github.com/shoaibyazdani/leo-agent/issues/new) · [MIT license](LICENSE) · [Attribution](NOTICE)
