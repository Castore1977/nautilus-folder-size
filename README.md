# Nautilus Folder Size

Estensione Python per **GNOME Files (Nautilus 4.0 / 4.1)** che aggiunge la colonna **Dimensione reale** con lo spazio su disco occupato da cartelle e file.

## Funzionalità

- Calcolo asincrono nativo sul main loop GLib tramite `Gio.Subprocess` e `du -s -x -B1` (zero thread Python, nessun blocco del GIL né dell'interfaccia di Nautilus).
- Formato leggibile in unità SI (`B`, `KB`, `MB`, `GB`, `TB`).
- Cache in memoria (TTL 60 s, invalidata automaticamente al cambio di `mtime`).
- Protezione da blocchi: coda con priorità (ricalcoli manuali e cartelle visibili prima delle cartelle nascoste), timeout di 60 s per cartella (180 s su richiesta manuale, con cache breve di 10 s in caso di timeout) ed esclusione dei percorsi virtuali (`/proc`, `/sys`, `/dev`, `/run`) e di rete.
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
2. Nella barra in alto a destra, clicca sulla freccia **`▾`** accanto al pulsante di cambio vista (elenco/griglia).
3. Seleziona **Colonne visibili...**.
4. Attiva **Dimensione reale** (e, se preferisci, disattiva la colonna nativa *Dimensione*).
5. *(Alternativa da terminale)*:
   ```bash
   gsettings set org.gnome.nautilus.list-view default-visible-columns "['name', 'FolderSize::size', 'type', 'date_modified']"
   ```

> **Opzionale (Vista icone):** in *Preferenze → Didascalie della vista icone*, puoi selezionare **Dimensione reale** per mostrarla sotto le icone.

## Disinstallazione

```bash
rm -f ~/.local/share/nautilus-python/extensions/nautilus_folder_size.py
nautilus -q
```
