# padel_termini

Obavijest na mobitel o **novim** slobodnim **double** terenima (90 min) u **Padel Embassyju**:
radnim danom s početkom **17–21 h**, vikendom **9–12 h**, za sljedećih 7 dana. Provjera ide
radnim danom svakih 5 minuta, vikendom svakih 10, i u 8:00, kad se otvori novi dan.

Program na tvom računalu otvori javnu stranicu kluba
(<https://playtomic.com/clubs/padel-embassy>) u pregledniku Edge, strelicom prođe kroz
sljedećih 7 dana, pročita slobodne termine i pošalje ti popis u aplikaciju **ntfy**. Rezerviraš sam,
u Playtomic aplikaciji. Program ništa ne rezervira.

> Playtomic blokira skripte koje izravno zovu njihov API, pa program čita samo ono što
> stranica prikaže u pregledniku. Ako Playtomic promijeni stranicu ili počne blokirati i to,
> program će javiti grešku.

## 1. Instalacija (jednom)

1. Instaliraj **Python** s <https://www.python.org/downloads/>. U instalaciji označi
   **„Add python.exe to PATH”**.
2. Preuzmi ovaj repozitorij (zeleni gumb **Code → Download ZIP**) i raspakiraj ga npr. u
   `Desktop\Cloude\playtomic_termini`.
3. Otvori **PowerShell** u tom folderu (u Exploreru: desni klik u folderu → *Open in Terminal*)
   i pokreni:

   ```powershell
   python -m pip install -r requirements.txt
   ```

   Edge već imaš, pa ne treba skidati poseban preglednik. Ako program javi da ne može
   pokrenuti preglednik, pokreni još: `python -m playwright install chromium`

## 2. Obavijesti na mobitelu

1. Instaliraj aplikaciju **ntfy** (Android/iOS) i u njoj **Subscribe to topic** s nekim
   teško pogodivim imenom, npr. `padel-embassy-k8x2q7`.
2. U folderu kopiraj `postavke.example.json` u `postavke.json` i u njega upiši to ime:

   ```json
   { "ntfy_topic": "padel-embassy-k8x2q7" }
   ```

3. Probaj:

   ```powershell
   python padel_obavijest.py --test-notify
   ```

## 3. Prvi test na pravoj stranici

```powershell
python padel_obavijest.py --any --days-ahead 1 --show --debug
```

Otvorit će se prozor preglednika, tablica će se pomaknuti na sutra, a na mobitel bi trebao
stići popis slobodnih double termina od 90 min (`--any` znači bilo koji sat).
Usporedi ga s tablicom na stranici.

**Ako ne radi**, u folderu `debug` su `stranica.png`, `stranica.html` i `odgovori.json`.
Pošalji ih (ili ispis iz PowerShella) pa ćemo prilagoditi program.

### Gumbi za rezervaciju

**Udarni termini** (pon–pet, početak 17–21 h) dolaze po tri u obavijesti, svaki sa svojim
gumbom (npr. „pon 17:00 C1”) koji otvara **plaćanje točno tog terena i termina** u Playtomic
aplikaciji (ili na webu, uz prijavu). Ostali termini (vikend) dolaze u jednoj obavijesti
„– ostali” kao popis, s jednim gumbom „Otvori klub” (klub u Playtomicu). Dodir same
obavijesti otvara aplikaciju ntfy.

## 4. Automatsko praćenje zakazanim zadacima (stariji način)

Program pamti što ti je već javio (`stanje.json`) i šalje obavijest **samo za nove slobodne
termine**: kad se otvori novi dan ili kad netko otkaže. Svaka provjera gleda sve dane od danas
do 7 dana unaprijed: **radne dane s početkom 17–21 h, vikende 9–12 h**. Noću (23–7 h) ne
provjerava. Kad nema interneta (npr. odmah nakon buđenja iz sleepa), pričeka do 90 s i
inače tiho preskoči provjeru. Grešku javlja tek kad 3 provjere zaredom ne uspiju. Termin koji
nestane pa se vrati unutar 3 sata ne javlja ponovno.

U PowerShellu, **u folderu projekta**, zalijepi cijeli blok. Napravi dva zadatka koja pokreću
`pythonw.exe` (Python bez prozora); ispis ide u `zapis.txt`:

```powershell
$py  = Join-Path (Split-Path (python -c "import sys; print(sys.executable)")) pythonw.exe
$dir = $PWD.Path
$set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -WakeToRun -ExecutionTimeLimit (New-TimeSpan -Minutes 20) -MultipleInstances IgnoreNew

# radnim danom svakih 5 minuta, vikendom svakih 10 (od 7 do 23 h)
$a1 = New-ScheduledTaskAction -Execute $py -Argument "padel_obavijest.py --watch --log zapis.txt" -WorkingDirectory $dir
$tw = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At "07:00"
$tw.Repetition = (New-ScheduledTaskTrigger -Once -At "07:00" -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration (New-TimeSpan -Hours 16)).Repetition
$te = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Saturday,Sunday -At "07:00"
$te.Repetition = (New-ScheduledTaskTrigger -Once -At "07:00" -RepetitionInterval (New-TimeSpan -Minutes 10) -RepetitionDuration (New-TimeSpan -Hours 16)).Repetition
Register-ScheduledTask -TaskName "Padel provjera" -Action $a1 -Trigger $tw,$te -Settings $set -Force

# svaki dan u 7:58 – čeka točno 8:00, kad se otvori novi dan
$a2 = New-ScheduledTaskAction -Execute $py -Argument "padel_obavijest.py --watch --log zapis.txt --start-at 08:00" -WorkingDirectory $dir
$t2 = New-ScheduledTaskTrigger -Daily -At 07:58
Register-ScheduledTask -TaskName "Padel obavijest" -Action $a2 -Trigger $t2 -Settings $set -Force
```

`-Force` zamjenjuje postojeće zadatke istog imena. Zadaci rade i na bateriji, ali laptop ne bude
pouzdano iz sleepa (vidi poglavlje 6). Dvije provjere se nikad ne pokreću istovremeno, a preglednik se otvara izvan ekrana.

Test:

```powershell
Start-ScheduledTask "Padel provjera"
Start-Sleep 60; Get-Content zapis.txt -Tail 15 -Encoding utf8
Get-ScheduledTaskInfo "Padel provjera" | Select LastRunTime, LastTaskResult, NextRunTime
```

- **Računalo mora biti upaljeno i ti prijavljen** (zaključan ekran je u redu). Iz sleepa se ne budi pouzdano, vidi poglavlje 6.
- Ručno pokretanje: `Start-ScheduledTask "Padel provjera"`
- Brisanje: `Unregister-ScheduledTask "Padel provjera" -Confirm:$false`
- Da ti opet javi sve trenutne termine, obriši `stanje.json`.

## 5. Stalno praćenje i prioritetni dani (preporučeno)

`padel_stalno.py` je jedan program koji zamjenjuje zadatke iz poglavlja 4. Drži Edge otvoren
izvan ekrana i provjerava od 7 do 23 h:

| Kada | Koliko često |
|---|---|
| postoji prioritetni dan (unutar 7 dana) | svake minute |
| ostali dani, pon–pet / vikend | svake 3 / 5 minuta |
| 8:00–8:05, dok se ne pojavi novi dan | svakih 20 s |

**Proba** (u folderu projekta): `python padel_stalno.py --minuta 5`

**Uključivanje:** dvoklik na `prioriteti.pyw` → **Uključi praćenje**. Postavi zadatak
„Padel stalno” i isključi (ne briše) stare. **Vrati stare zadatke** vraća sve kako je bilo.
U istom prozoru u kalendaru biraš prioritetne
dane (žuti su već na popisu), a na vrhu vidiš radi li praćenje i kad je bila zadnja provjera.

- Prioritetni termini stižu kao hitna obavijest (🚨) s gumbom za svaki teren.
- Obavijest navodi kad je termin prvi put viđen.
- Udarni termin koji nestane pa se vrati nakon 30 min opet se javlja (vikend: nakon 3 h).
- Dok je laptop na punjaču, program mu ne da da zaspi. Zaklapanje ovisi o postavkama Windowsa.
- Ako Playtomic odbija provjere (403/429), program uspori na 5–30 min i javi ti.
- Ako se zaglavi, sam se ugasi, a zadatak ga pokrene za najviše 5 minuta.
- Zapis je u `zapis_stalno.txt`, popis prioriteta u `prioriteti.json`.

### Svaki tjedan isti dan

U prozoru odaberi dan i raspon te uključi **Ponavljaj svaki tjedan**, ili s mobitela pošalji
`prati svaki pon 20-21:30`. Ostaje na popisu dok ga ne makneš. Ako za neki datum dodaš i
zaseban prioritet, za taj datum vrijedi njegov raspon.

### Naredbe s mobitela (Telegram)

Obavijesti o terminima stižu u ntfy, a naredbe šalješ svom Telegram botu:

1. U Telegramu otvori **@BotFather**, pošalji `/newbot` i upiši ime i korisničko ime bota.
2. U prozoru „Padel prioriteti” klikni **Telegram** i zalijepi token koji si dobio.
3. Botu pošalji kod iz prozora (praćenje mora biti uključeno).

Naredbe: `slobodno`, `prati pet 18-21`, `prati 18.1. 18-21`, `prati svaki pon 20-21:30`,
`makni pet`, `makni svaki pon`, `pauza do 10.1.`, `nastavi`, `status`. Bilo što drugo vrati popis.
Bot sluša samo tvoj razgovor. Rade dok je uključeno stalno praćenje i laptop budan; poslane u
međuvremenu izvrše se kad se probudi (Telegram ih čuva 24 sata). Token je u `postavke.json`,
ne dijeli ga. Bez Telegrama iste naredbe rade na ntfy topicu `ntfy_naredbe` iz iste datoteke.

Kad javljeni udarni ili prioritetni termin više nije slobodan u dvije provjere zaredom, stigne
tiha obavijest. Ako se opet oslobodi, javlja se kao nov.

## 6. Alarm kad provjere stanu

Laptop koji spava ne može javiti da spava, pa to radi besplatni servis healthchecks.io:

1. Na <https://healthchecks.io> napravi račun i novi *check*.
2. Raspored: *Cron*, izraz `*/15 7-22 * * *`, zona `Europe/Zagreb`, *Grace Time* 20 minuta.
3. Pod *Integrations* uključi način obavještavanja (npr. e-mail ili ntfy).
4. *Ping URL* upiši u `postavke.json`:
   `{ "ntfy_topic": "...", "alarm_url": "https://hc-ping.com/..." }`

Program se javlja nakon svake uspješne redovne provjere.

**Sleep:** zadaci koji se ponavljaju svakih nekoliko minuta ne bude laptop pouzdano. Laptop drži
na punjaču i isključi sleep na punjaču: `powercfg /change standby-timeout-ac 0`.

## Postavke

Na vrhu `padel_obavijest.py`:

| Postavka | Zadano | Značenje |
|---|---|---|
| `WORKDAY` | `17:00`–`21:00` | početak termina pon–pet |
| `WEEKEND` | `09:00`–`12:00` | početak termina sub–ned |
| `WINDOWS` | svi dani | koji dan koristi koji raspon (dan koji nije naveden se preskače) |
| `DURATION` | `90` | trajanje u minutama |
| `DAYS_AHEAD` | `7` | koliko dana unaprijed se termini otvaraju |
