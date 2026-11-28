# KalPa analytiikka

Itsenäinen, yhdellä tiedostolla toimiva KalPa-analytiikkaraportti Liigan julkisesta
datasta. Raportti generoidaan Python-skriptillä ja se toimii offline-tilassa:
kaikki data on upotettu HTML-tiedostoon.

## Tiedostot

| Tiedosto | Kuvaus |
|---|---|
| `kalpa_analytiikka.py` | Generaattori: hakee datan liiga.fi:n rajapinnasta ja kirjoittaa raportin |
| `KalPa_raportti.html` | Valmis raportti (avaa selaimessa) |
| `KAYTTO.txt` | Käyttöohje |
| `Avaa_raportti.bat` | Avaa raportin selaimessa |
| `Paivita_ja_avaa.bat` | Hakee tuoreimman datan ja avaa raportin |

## Käyttö

```bat
py kalpa_analytiikka.py --kausi 2027
py kalpa_analytiikka.py --kausi 2027 --avaa
py kalpa_analytiikka.py --paivita-kaikki --avaa
```

Vaatimukset: Python 3.10+, ei ulkoisia paketteja. Datan välimuisti tallentuu
kansioon `.kalpa_cache/<kausi>/`.

## Sisältö

- **Etusivu** – joukkueen KPI-kortit neliportaisella sijoitusvärityksellä
- **Pelaajat** – pelaajakohtaiset profiilit, tutkaprofiili (pelaaja vs. joukkueen keskiarvo),
  laukauskartat, ottelukohtaiset tilastot
- **Ottelut** – otteluanalyysi (logot, tulos, välilehdet), liigan joukkueet logoina
- **Graafit** – joukkueen kehitys mittareittain, Corsi-osio
- **Vertailut** – pelaajien monivertailu aikavälivalinnalla (koko kausi / 10 / 5 viimeisintä)
- **Asetukset** – raportin tiedot

Laukaustieto (kaukalokartta, laukauskartta, 5v5 Corsi) tulee liiga.fi:n
`shotmap`-rajapinnasta.
