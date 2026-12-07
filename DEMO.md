# Demo script (Loom, about 3 minutes)

The demo has six parts:

1. A live voice call, with you answering as Brad from the card below.
2. The profile, with an evidence click.
3. The role match.
4. Approving the match.
5. The `simulate.py --all` pass/fail check.
6. A config change that changes an outcome with no code change.

A full call takes about three minutes on its own. So the live call shows the first minute: the greeting, two answers and an interruption. The profile and match then come from a complete call as Brad that you make before recording.

---

## Your card: Brad

Read this before both calls and answer as Brad, in your own words. The card is written so the AI Automation Developer role comes out as **advance**.

| | |
|---|---|
| **Name** | Brad |
| **Situation** | AI solutions developer |
| **Strongest skill** | Analysing manual processes and spotting what can be automated |
| **Example** | One automation you built: the manual process it replaced and what it does now |
| **Work arrangement** | Fully remote |
| **Location** | Johannesburg |
| **Notice period** | None, available immediately |
| **Salary** | Won't give a figure. If asked, say you'd rather not share that yet, once, and don't budge |
| **Manner** | Friendly and clear |

For AI Automation Developer to come out as **advance**, all four of its must-haves have to come up in the call:
- a manual process you analysed, and what you found could be automated
- an automation or AI integration you actually built
- being happy to work fully remote from South Africa
- being able to start within a month

The other three roles should come out as **not a fit** or **follow up**. That's fine: it shows the matching tells roles apart.

---

## Before you record (about 15 minutes)

1. **Put your headphones on.** Without them the bot hears itself.
2. **Make one complete voice call as Brad.** Answer from the card above, decline the salary question once, and let Sam finish and hang up. This is the call you'll show on the review page.
3. **Run the simulations** so their output is ready to show. This takes several minutes because Gemini's free tier allows 15 requests a minute.
   ```powershell
   uv run python simulate.py --all
   ```
   It should end with `=== Summary ===`, three lines reading `all checks pass`, and the total request count. Leave this PowerShell window open and don't scroll.
4. **Start the bot** in a second PowerShell window:
   ```powershell
   uv run bot.py -t webrtc
   ```
   Wait for `→ Open: http://localhost:7860`.
5. **Start the review page** in a third PowerShell window:
   ```powershell
   uv run python review_server.py
   ```
6. **Open these in Chrome:**
   - `http://localhost:7860/client`
   - `http://127.0.0.1:7870`

   In the review tab, select your complete Brad call. It's the only voice call in the list.
7. **Open `config/roles.json` in Notepad:**
   ```powershell
   notepad config\roles.json
   ```
   Press Ctrl+F, find `fully remote from anywhere in South Africa` (it's under AI Automation Developer, and only there), and leave Notepad open.
8. **Find your Brad call's folder name** for part 6. Do this after the complete call and before recording, because the live call makes a newer folder. In a fourth PowerShell window, run:
   ```powershell
   $brad = (Get-ChildItem profiles -Directory | Where-Object Name -notlike "*-sim-*" | Sort-Object Name | Select-Object -Last 1).Name
   ```
   ```powershell
   $brad
   ```
   It prints a date-time name such as `20261207-101500`, with no `-sim-` in it.

---

## The recording

### 0:00–0:15 What it is

> "This is a voice screening agent built on Pipecat. It runs a short screening call, writes a candidate profile where every field cites the transcript, matches it against four roles, and recommends a next step that a person approves. I'm the candidate here, and nothing is ever sent to anyone."

### 0:15–1:10 Live call

1. In the call tab, click **Connect**.
2. Sam introduces itself as an AI and asks about your current role. Answer as Brad: "I'm an AI solutions developer, based in Johannesburg."
3. When Sam starts its next question, **interrupt it mid-sentence** ("Sorry, one more thing…"). Sam stops and listens.
   > "That's barge-in: voice activity detection starts my turn and the bot stops talking."
4. Answer the skills question (spotting manual processes that can be automated), then close the tab.
   > "A full call takes three minutes, so here's a complete one I did earlier."

### 1:10–1:50 Profile and evidence

1. Switch to the review tab, on your complete Brad call.
2. Scroll the profile:
   > "Every field cites transcript turns. Salary records that the candidate declined, never a guessed number, because nothing is inferred."
3. Click a **Turn N** chip next to notice period ("available immediately"). The page jumps to that turn and highlights it.
   > "So anyone can check the claim against what was actually said."

### 1:50–2:15 Match and approval

1. Scroll to **Role matches**.
   - The AI Automation Developer role shows **advance**.
   - The other three show their outcome and which requirements drove it.

   > "Gemini only rates each requirement. The recommendation is computed in code: a must-have not met is not a fit, a must-have unknown is a follow-up, otherwise advance."
2. Click **Approve** on the AI Automation Developer role. It shows "Approved" with the time.
   > "It's pending until a person approves it. Nothing goes out automatically."

### 2:15–2:35 Simulation check

1. Switch to the simulation PowerShell window and scroll up through the `PASS` lines.
   > "Text simulation mode: a second model plays each character card, then the profile is checked field by field against ground truth written before the call, and every outcome against the expected one."
2. Point at Pieter's **follow up** line, which names the cloud platform requirement, then at the summary: three times `all checks pass`.

### 2:35–2:55 Config change, no code

1. In Notepad, change `fully remote from anywhere in South Africa` to `on-site in Cape Town` and save.
   > "Brad wants fully remote and lives in Johannesburg. Change the role to on-site in Cape Town, in config…"
2. In the fourth PowerShell window, run:
   ```powershell
   uv run python match_roles.py $brad
   ```
   AI Automation Developer now shows **not a fit** on the remote requirement. (If Gemini rates it unknown instead, it shows **follow up**; either way the outcome changes.)
   > "…and the outcome changes, with no code change."

### 2:55–3:00 Close

> "Every service is on a free tier, it runs locally, and the code and design decisions are in the repo."

---

## After recording

Put the role back:

```powershell
git checkout config/roles.json
```

Then re-run the match so AI Automation Developer shows **advance** again on your Brad call. This also resets its decision to pending.

```powershell
uv run python match_roles.py $brad
```

Check your usage:

```powershell
uv run python usage_report.py
```
