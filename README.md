# Nautilus Folder Size

Estensione Python per **GNOME Files (Nautilus 4.0 / 4.1)** che aggiunge la colonna **Dimensione reale** con lo spazio su disco occupato da cartelle e file.

## Funzionalità

- Calcolo asincrono in background tramite `du -s -x -B1` (non blocca l'interfaccia di Nautilus).
- Formato leggibile in unità SI (`B`, `KB`, `MB`, `GB`, `TB`).
- Cache in memoria (TTL 60 s, invalidata automaticamente al cambio di `mtime`).
- Protezione da blocchi: timeout di 4 s per cartella (15 s su richiesta manuale) ed esclusione dei percorsi virtuali (`/proc`, `/sys`, `/dev`, `/run`) e di rete.
- Voce nel menu contestuale **Ricalcola dimensione** per aggiornare singole cartelle o l'intera vista.

## Installazione

Richiede `nautilus-python` (su Arch/CachyOS: `sudo pacman -S python-nautilus` o `nautilus-python`).

```bash
mkdir -p ~/.local/share/nautilus-python/extensions
ln -sf "$(pwd)/nautilus_folder_size.py" ~/.local/share/nautilus-python/extensions/nautilus_folder_size.py
nautilus -q
```

## Attivazione della colonna in Nautilus

1. Apri **File** (Nautilus) in **Vista elenco**.
2. Fai clic destro sulla barra delle intestazioni delle colonne (es. su *Nome* o *Dimensione*).
3. Seleziona **Dimensione reale** (e, se preferisci, deseleziona la colonna nativa *Dimensione*).

> **Opzionale (Vista icone):** in *Preferenze → Didascalie della vista icone*, puoi selezionare **Dimensione reale** per mostrarla sotto le icone.

## Disinstallazione

```bash
rm -f ~/.local/share/nautilus-python/extensions/nautilus_folder_size.py
nautilus -q
```
