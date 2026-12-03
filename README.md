# Vems tur?

En Discord-bot för två personer som jobbar ihop via pull requests på GitHub:
en **kodare** som öppnar PR:er och en **granskare** som granskar dem. Boten
taggar den som har turen i hens egen kanal och byter sin profilbild till
samma bild som den personen.

Boten läser bara PR:erna i det bevakade repot. Den lägger ingen kod eller
inställning där.

## Så går turen runt

| Händelse i det bevakade repot | Vems tur | Vad boten gör |
| --- | --- | --- |
| Ny PR, eller ett utkast markeras "Ready for review" | Granskaren | Taggar granskaren med länk och instruktioner |
| Granskaren skickar en granskning eller skriver en kommentar på PR:en | Kodaren | Taggar kodaren med granskningen eller kommentaren |
| Kodaren kommenterar på PR:en (eller klickar **Re-request review**) efter sina fixar | Granskaren | Taggar granskaren igen |
| Kodaren pushar ett nytt commit till en öppen PR | Granskaren | Taggar granskaren med de nya commitsen och en länk till bara det som ändrats. Har granskaren redan granskat just det commitet räknas granskningen |
| Granskaren skickar **Approve** | Kodaren | Säger åt kodaren att merga |
| PR mergas eller stängs | Granskaren om fler PR:er väntar, annars kodaren | Kort meddelande |
| Någon skriver (kommentar, granskning eller svar i en radkommentartråd) i en PR som redan är mergad eller stängd | Den andra | Taggar den andra med inlägget. Gäller PR:er som ändrats de senaste 30 dagarna |
| Kodaren eller granskaren reagerar med ✅ på ett meddelande i någon av de två kanalerna | Den andra | Taggar den andra med en länk till meddelandet och sätter 🔁 på det |

### Lämna över turen med ✅

Allt händer inte på GitHub. Reagera med ✅ på ett meddelande (vilket som
helst, inte bara botens) i någon av de två kanalerna, så går turen till den
andra. Det är den som reagerar som lämnar ifrån sig turen.

- Varje meddelande kan lämna över turen en gång.
- Bara de 50 senaste meddelandena i varje kanal kollas.
- Andras och botars reaktioner räknas inte. Reagerar båda på samma
  meddelande mellan två kollar händer ingenting.
- ✅ som fanns innan funktionen startade räknas inte.
- Turen gäller tills nästa sak händer på GitHub, då tar PR:erna över igen.

Utkast ignoreras tills de är redo. Det är alltid senaste inlägget som avgör:
skrev granskaren sist är det kodarens tur, och tvärtom. Efter en Approve
ändrar kommentarer ingenting, men ett nytt commit ger granskaren turen igen. Ett nytt
commit räknas även när granskningen gjordes utanför GitHub. Kommentarer från botar räknas inte. Första kollen skickar en sammanfattning till granskaren om det redan
finns PR:er som väntar, så att inget som öppnades innan boten startade missas.

## Så körs den

GitHub Actions (`.github/workflows/poll.yml`) kollar varje minut. En körning
håller på i knappt sex timmar (GitHubs gräns per jobb) och startar sedan
nästa själv. Ett schema varje timme startar om kedjan om den skulle brytas.

Det drar runt 43 000 Actions-minuter i månaden, vilket är gratis i publika
repon. I ett privat repo räcker inte gratisminuterna; ändra då workflowen
till ett glesare schema.

## Installation

Lägg in tre hemligheter under *Settings > Secrets and variables > Actions >
New repository secret*:

| Namn | Innehåll |
| --- | --- |
| `DISCORD_BOT_TOKEN` | Botens token från Discord Developer Portal |
| `WATCH_REPO_TOKEN` | En fine-grained GitHub-token med endast **Pull requests: Read-only** på det bevakade repot |
| `BOT_CONFIG` | JSON med repo, personer och kanaler, se nedan |

```json
{
  "watch_repo": "agare/repo",
  "coder":    {"name": "Namn", "discord_id": "123", "channel_id": "456"},
  "reviewer": {"name": "Namn", "discord_id": "789", "channel_id": "012"}
}
```

Boten behöver *View Channel*, *Send Messages*, *Embed Links* och *Read
Message History* i båda kanalerna, och gärna *Add Reactions* (för 🔁). Starta sedan med *Actions > Vems tur > Run workflow*.

Valfria Actions-variabler: `POLL_INTERVAL` (sekunder mellan kollar,
standard 60) och `LOOP_SECONDS` (hur länge en körning håller på, standard
20700).

## Integritet i ett publikt repo

- **Inga projektuppgifter i koden.** Repo, namn, Discord-id:n och kanaler
  finns bara i hemligheten `BOT_CONFIG`.
- **Tysta loggar.** Actions-loggar är publika. Boten skriver aldrig ut namn,
  PR-nummer, id:n, adresser eller vems tur det är, bara t.ex.
  "Kollen misslyckades: GitHub svarade 401".
- **Krypterat läge.** Vad boten redan har sagt sparas i Actions-cachen,
  krypterat med en nyckel som härleds ur Discord-token.
- **Minsta rättighet.** GitHub-token kan bara läsa PR:er i ett enda repo.

Det som syns för alla: koden, att repot finns, och när körningarna startar
och slutar.

## Köra lokalt

```
python -m unittest discover -s tests -v
TURN_BOT_DRY_RUN=1 WATCH_REPO_TOKEN=... BOT_CONFIG='{...}' python bot.py   # skickar inget till Discord
```
