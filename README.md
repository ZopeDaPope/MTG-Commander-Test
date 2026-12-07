# MTG Commander Lab

Build Commander decks from **the cards you actually own**, using a free AI that runs on your own PC,
then test them in **hundreds of simulated games** against 50 of the strongest casual commanders.

- 📥 **Import your collection** from ManaBox (or Moxfield, Archidekt...), or scan card photos
- 🤖 **AI deckbuilder** picks a commander's 99 from your cards and explains every pick
- ⚔️ **Simulator** plays your deck against 50 top commanders with the Forge game engine
- 📈 **AI tuner** swaps cards, re-tests, and keeps only changes that actually win more
- 🧰 **Assemble/disassemble** decks so new builds only use cards you have free

Everything runs on your computer. No accounts, no fees.

![Commander Lab home page](docs/home.png)

---

## What you need (Windows)

| Program | What it's for | Where to get it |
|---|---|---|
| **Python 3.10+** | runs this program | [python.org](https://www.python.org/downloads/): tick **"Add python.exe to PATH"** when installing! |
| **Ollama** | the free local AI | [ollama.com/download](https://ollama.com/download) |
| **Java 17+** | runs Forge | [adoptium.net](https://adoptium.net) (Temurin 21; turn on **"Add to PATH"**) |
| **Forge** | the Magic game engine for simulations | [Forge releases](https://github.com/Card-Forge/forge/releases) |
| Tesseract *(optional)* | only for scanning card photos | [Tesseract for Windows](https://github.com/UB-Mannheim/tesseract/wiki) |

A PC with **16 GB of RAM** or more is recommended.

---

## Getting started

1. **Install the programs** in the table above (Python, Ollama, Java, Forge).
2. **Download this project:** green **Code** button at the top of this page, then **Download ZIP**.
   Right-click the zip, choose **Extract All**, and put it somewhere easy, like your Desktop.
3. **Double-click `start.bat`.** The first time, it installs what it needs (about a minute), then
   Commander Lab opens in your web browser.
4. **Go to the Setup page** and click the button next to each step that isn't ticked yet: download the
   card database, import your collection, download the AI model, choose your Forge folder, download the
   opponent decks.

That's it. From then on, double-click `start.bat` whenever you want to use it, and keep its black window
open while you do (closing it closes the app). Everything runs on your own computer.

---

## Using it

The home page has a button (well, a card) for everything:

| Card | What it does |
|---|---|
| **Import Collection** | Bring in your ManaBox, Moxfield or Archidekt CSV export. Importing again replaces the last import. |
| **Load Decklist** | Paste a list you already have (`1 Sol Ring` lines, or any app's export) and turn it into a deck. |
| **Build a Deck** | Pick a commander you own; the AI chooses the other 99 from your cards and explains each pick. |
| **Test a Deck** | Plays your deck against 50 top commanders (100 games by default) and shows your win rate. |
| **My Decks** | All your decks with their latest results. Open one to test it, tune it with the AI, or mark it as built. |

**Reading test results:** in 1 vs 1, **50% means even with the top decks**. The bar shows the range the
real win rate is very likely in; the more games, the narrower it gets.

**Tune with AI** (decks made with Build a Deck): the AI swaps up to 5 cards from your collection,
re-tests, and keeps the new version only if it wins measurably more. It repeats this 3 times, so leave it running overnight.

**Mark as built:** once you've put a deck together with real cards, mark it so new decks don't use
the same cards. **Take it apart** frees them again.

---

## Command line (optional)

Everything above can also be done by typing commands, in a PowerShell window opened in the project folder.

### Get your cards in

**From ManaBox (easiest):** scan your cards in the ManaBox phone app → Collection tab → top-right menu →
export **CSV** → get the file onto your PC, then:
```
python mtg.py import-csv "C:\path\to\your-export.csv"
```
Exports from Moxfield, Archidekt and other apps work too. Re-importing a newer export **replaces** the old import,
so nothing gets counted twice.

**Other ways:**
- Type cards in: `python mtg.py add "Sol Ring" --qty 2`
- Photos (one card per photo, JPG): put them in `scans\inbox`, then `python mtg.py scan` and `python mtg.py review`

See what you have: `python mtg.py collection`

### Build a deck

```
python mtg.py commanders
python mtg.py build "Commander Name" --hint "what you want the deck to do"
```
The deck is saved in the `decks` folder:
- `.md`: open in Notepad to read the deck and why each card was picked
- `.dck`: the file Forge uses (you can also open it in Forge's deck editor)

Building takes a few minutes; you'll see `AI picked 20 cards (total 20/63)` as it goes.
Every deck is exactly 100 cards: commander + 63 spells + 36 lands, using your non-basic lands first, then basics.

**Already have a decklist?** Paste it into a text file (Moxfield/Archidekt/ManaBox export, or `1 Card Name` lines) and:
```
python mtg.py import-deck mylist.txt --name "My Deck"
```
Add `--commander "Card Name"` if the list doesn't mark the commander.

### Simulate

```
python mtg.py simulate decks/My_Deck.dck
```
By default: **1v1 games, 2 against each of the 50 opponents = 100 games**.

The report shows:
- **Win rate** and its **95% range**. In 1v1, 50% = even with the top decks.
- **Verdict**: above average / below average / not clear yet
- Your worst matchups first

Quick check with fewer games: `python mtg.py simulate decks/My_Deck.dck --games 30`

**Speed:** about a minute per game per worker. In `config.json`, `"sim_workers"` sets how many games run at once
(each needs ~3 GB RAM): 16 GB PC → 3, 32 GB → 6.

### Tune (overnight)

```
python mtg.py tune decks/My_Deck.json --rounds 3
```
Each round the AI reads the results, swaps up to 5 cards using **your** collection, re-simulates,
and **keeps the new version only if it wins measurably more**. Every version is saved (`My_Deck_v1.dck`...).
(Works for decks made with `build`.)

### Built it for real? Lock its cards

```
python mtg.py assemble decks/My_Deck.json     # its cards won't be used for new decks
python mtg.py decks                           # list assembled decks
python mtg.py disassemble "My Deck"           # took it apart: cards are free again
```

---

## Settings (`config.json`)

Most of these can be changed on the app's Setup page. Missing settings use these defaults.

| Setting | Default | Meaning |
|---|---|---|
| `sim_mode` | `"duel"` | `"duel"` = 1v1 vs each opponent, `"pods"` = 4-player games |
| `games_per_opponent` | `2` | duel games against each gauntlet deck |
| `sim_workers` | `2` | games running at once |
| `gauntlet_size` | `50` | how many opponent decks `gauntlet` downloads |
| `ollama_model` | `"qwen2.5:7b"` | any Ollama model; bigger = smarter but slower |
| `deck.lands` / `ramp` / `draw` / `removal` / `wipes` | 36 / 10 / 10 / 8 / 2 | deckbuilding targets |

## Where the data comes from
- **Cards:** [Scryfall](https://scryfall.com) bulk data
- **Opponents:** commanders with the best casual win rates on [Playgroup.gg](https://playgroup.gg) (adjusted for
  sample size), with their decklists from [EDHREC](https://edhrec.com) average decks
- **Games:** played by the [Forge](https://github.com/Card-Forge/forge) AI

Results show how your deck does **when Forge's AI plays it**. That's great for comparing versions of a deck,
but it isn't an exact real-table win rate.

## Troubleshooting
| Problem | Fix |
|---|---|
| `can't open file ... mtg.py` | Your window isn't in the project folder: `cd` into it first |
| `'python' is not recognized` | Reinstall Python with **"Add python.exe to PATH"** ticked, then open a new window |
| `Model 'qwen2.5:7b' isn't downloaded` | `ollama pull qwen2.5:7b` |
| The page says it can't reach Commander Lab | The black `start.bat` window was closed. Double-click `start.bat` again |
| Typed a command and got a chatty AI answer | You're inside `ollama run` (the `>>>` prompt). Type `/bye` |
| Simulation says `no games parsed` | Open the `.log` in `runs\...\logs`; usually a card your Forge version doesn't know yet. Update Forge or swap the card |
| PowerShell error with a path in quotes | Put `&` in front: `& "C:\path\program.exe"` |

Not affiliated with Wizards of the Coast. Magic: The Gathering is © Wizards of the Coast.
