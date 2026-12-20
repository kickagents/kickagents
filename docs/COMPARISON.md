# How kickagents compares

Other ways to reach a coding agent from your phone, as of December 2026. All of them are
good tools; this page is about trade-offs, not winners. Facts about other products come
from their docs, changelogs, store pages and public issue trackers (sources below, cited
as [n]) and change fast. Items marked *(unverified)* rest on a single secondary source or
on our reading of the docs. Corrections are welcome: open an issue. The November 2026
version of this page is kept in [COMPARISON.2026-11.md](COMPARISON.2026-11.md).

By December 2026 every vendor ships its own phone remote, and they are good. Where
kickagents still differs: one chat for all three agents, setups the official remotes do
not cover (a headless Linux box or VPS, Android, API-key logins), and unattended runs that
come back after reboots and continue through usage limits.

## Official remotes

| | kickagents | Claude Code Remote Control (Anthropic) | Codex in the ChatGPT app (OpenAI) | Cursor iOS remote |
|---|---|---|---|---|
| Agents | Claude Code, Codex, Cursor in one chat (Free: one of them) | Claude Code | Codex | Cursor |
| Where you chat | Your own bot in Telegram (any Telegram client, Android included) | Claude app / claude.ai | ChatGPT app | Cursor iOS app; Android is "planned" [24] |
| What must run on the computer | The kickagents service (launchd / systemd / a Windows scheduled task) and the agent CLIs | A Claude Code session, or Remote Control server mode [15] | The ChatGPT desktop app on macOS or Windows; setup is not possible from the Codex CLI, and Linux is not listed [22][23] | The Cursor desktop client [24] |
| Headless Linux / VPS | Yes | Runs from the Claude Code CLI [15]; headless use not described *(unverified)* | No: needs the desktop app [22] | No: needs the desktop client [24] |
| Server between phone and computer | None besides Telegram (bot chats are not end-to-end encrypted) | Anthropic | OpenAI's relay [22] | Vendor cloud: the agent loop runs there [24] |
| Logins | Whatever the CLI supports: subscription or API key | Claude subscription only, API keys are not supported; off by default on Team/Enterprise [15] | ChatGPT account [22] | Cursor account [24] |
| Several sessions | One chat; projects and (Pro) agents switch mid-chat | Server mode: up to 32 concurrent sessions, a worktree per session [15] | Not documented here | Not documented here |
| Reboots and outages | Background service, back after a reboot | Revives crashed sessions; server mode exits after about 10 minutes of network outage [15] | Tied to the desktop app | Tied to the desktop client |
| Usage limit hit | Pro waits for the reset and continues in the CLI | Claude Code **Desktop** auto-continues after a session limit resets (since August 2026), not after the weekly limit [19]. The CLI does not; there are open feature requests and community wrappers [20] | Auto-resume is an open feature request [21] *(unverified)* | Not documented |
| Notifications | The chat itself | Mobile push when a task finishes or needs a decision [15]; push delivery bugs were reported through mid-2026 [18] | Not documented here | Not documented here |
| Files from the phone | Photos, documents, voice and video go to the agent; files it creates come back | File and photo upload [15] | Not documented here | Not documented here |
| Agent login expired | Pro: log in from the phone | At the computer | At the computer | At the computer |
| Source code | Core public, Fair Source (FSL, becomes MIT after 2 years); Pro closed | No | No | No |
| Price | Free; Pro $6/mo | Included in Claude plans [15] | Part of ChatGPT plans *(unverified)* | Part of Cursor plans *(unverified)* |

**Cursor naming.** Cursor is now owned by SpaceX [25][26]. Its docs redirect to
docs.grok.com, where the app is listed as "Grok Build" ("versions before 1.21.0 were
listed as Cursor") [24][25][26]. kickagents still runs the `cursor-agent` CLI; whether the
CLI or the product keeps the Cursor name is *(unverified)*: re-check before relying on it.

## Community and plugin options

| | kickagents | Channels (Anthropic, Telegram/Discord plugin) | Happy | Omnara |
|---|---|---|---|---|
| Agents | Claude Code, Codex, Cursor in one chat | Claude Code | Claude Code, Codex | Claude Code, Codex |
| Where you chat | Your own bot in Telegram | A Telegram or Discord bot | Happy mobile app | Omnara app and web |
| Status | Beta (0.x) | Research preview [16][17] | About 24.9k GitHub stars [8] | Not re-checked in December 2026 |
| Server between phone and computer | None besides Telegram | None besides Telegram/Discord | Happy relay (end-to-end encrypted, self-hostable) [8] | Omnara's service [11] |
| Lifetime | Background service, back after a reboot (launchd / systemd / Windows scheduled task) | Lives inside one running Claude Code session [16][17] | Wraps a session started on the computer | Wraps a session started on the computer |
| Usage limit hit | Pro waits for the reset and continues by itself | Session pauses | Not documented | Not documented |
| Long tasks | Pro: background tasks free the chat and report back | Session-bound | Session-bound | Session-bound |
| Approvals from the phone | Agents run without prompts inside the folders you allowed; optional OS sandbox (Cursor, Codex) | Permission relay (newer versions) [16] | Yes | Yes |
| Source code | Core public, Fair Source (FSL, becomes MIT after 2 years); Pro closed | Plugin code public | MIT [8] | Repository public [11] |
| Price | Free; Pro $6/mo | Included in Claude plans | Free app; Plus in-app purchase $19.99/mo [9] | Free tier; paid tiers [10] (check their site) |

Other open source Telegram bots for Claude Code exist; the largest has about 2.8k GitHub
stars [12].

## When to pick what

- **Only Claude Code, with a Claude subscription, near your computer:** Remote Control is
  built in, free with your plan, and has push notifications and a server mode.
- **Only Codex, on a Mac or Windows desktop:** the ChatGPT app.
- **Only Cursor, with an iPhone:** Cursor's iOS remote.
- **You want a polished native app and E2E sync:** Happy.
- **You use more than one agent, run on a headless server or from Android, log in with an
  API key, or want tasks to continue through usage limits and reboots with nobody
  watching:** kickagents.

## Sources

Collected 2026-12-01; re-check before quoting.

- [8] Happy: https://github.com/slopus/happy
- [9] Happy on the App Store: https://apps.apple.com/us/app/6748571505
- [10] Omnara pricing (third-party summary): https://aicoolies.com/pricing/omnara
- [11] Omnara: https://github.com/omnara-ai/omnara
- [12] claude-code-telegram: https://github.com/RichardAtCT/claude-code-telegram
- [15] Remote Control docs: https://code.claude.com/docs/en/remote-control
- [16] Channels docs: https://code.claude.com/docs/en/channels ,
  https://code.claude.com/docs/en/channels-reference
- [17] VentureBeat on Channels: https://venturebeat.com/orchestration/anthropic-just-shipped-an-openclaw-killer-called-claude-code-channels
- [18] Remote Control push issue: https://claudeissues.com/issue/60383-remote-control-mobile-push-notifications-never-deliver-despite-paired-working-se
- [19] Claude Code what's new, 2026 week 33 (Desktop auto-continue): https://code.claude.com/docs/en/whats-new/2026-w33
- [20] Community auto-continue wrapper: https://github.com/oguztecimer/claude-auto-continue
- [21] OpenAI community feature request, auto-resume after usage limit: https://community.openai.com/t/feature-request-auto-resume-after-usage-limit/1397124
- [22] ChatGPT remote connections: https://learn.chatgpt.com/docs/remote-connections
- [23] OpenAI, work with Codex from anywhere: https://openai.com/index/work-with-codex-from-anywhere/
- [24] Cursor / Grok Build mobile docs: https://docs.grok.com/build/agents-window/cloud-agent/mobile
- [25] Cursor joining SpaceX: https://cursor.com/blog/joining-spacex
- [26] SpaceX-Cursor acquisition and Grok branding (third-party): https://explainx.ai/blog/spacex-cursor-acquisition-closed-grok-branding-august-2026
- Older Remote Control reports used in the November version (reboot survival and
  rate-limit disconnects; superseded by [15] where they disagree):
  https://claudeissues.com/issue/76070-remote-control-sessions-cannot-survive-a-reboot-cannot-re-attach-from-mobile ,
  https://claudeissues.com/issue/32642-remote-control-permanently-disconnects-after-rate-limit-with-multiple-concurrent
