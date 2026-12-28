# Installazione rapida

<p align="center">
  <img src="static/visualtronics-logo.png" alt="Visualtronics" width="250">
</p>
<p align="center">
  <strong>Visualtronics s.a.s.</strong><br>
  Via Galimberti, 75/2 &ndash; 10040 Piobesi Torinese<br>
  C.F./P.I. 02638430047 &ndash; <a href="mailto:info@visualtronics.com">info@visualtronics.com</a>
</p>

Questa guida e' pensata per installare il portale direttamente su Raspberry Pi OS.

## Metodo consigliato: installazione guidata

Sul Raspberry:

```bash
sudo apt-get update
sudo apt-get install -y git
cd /tmp
git clone https://github.com/andreakys/raspberry-wifi-portal.git
cd raspberry-wifi-portal
sudo chmod +x scripts/install.sh
sudo ./scripts/install.sh --interactive
```

Lo script chiede:

- SSID dell'hotspot temporaneo
- password dell'hotspot temporaneo
- password di accesso al portale, oppure la genera automaticamente se lasci vuoto
- porta HTTP del portale
- profilo recovery: `stable`, `balanced` o `unstable`

Alla fine collegati all'hotspot configurato e apri:

```text
http://192.168.4.1
```

Dopo il login il portale mostra `Documenti utente`: la guida rapida e la scheda accesso possono essere scaricate direttamente come PDF. Portale e documenti riportano logo e contatti Visualtronics; la scheda contiene anche SSID hotspot, password, indirizzo portale e QR cliccabile.
In alto trovi anche il numero di versione, utile per verificare se il servizio sta eseguendo davvero l'ultimo codice installato.

## Installazione non interattiva

Utile per reinstallazioni o provisioning ripetibili:

```bash
sudo ./scripts/install.sh \
  --ssid Pi-Setup \
  --password 'ChangeMe123!' \
  --portal-password 'CambiaQuestaPassword!' \
  --profile balanced
```

Opzioni utili:

```text
--ssid VALUE        Imposta l'SSID dell'hotspot temporaneo
--password VALUE    Imposta la password dell'hotspot temporaneo
--generate-hotspot-password
                    Genera una password hotspot diversa per questo dispositivo
--portal-password VALUE
                    Imposta la password di accesso al portale web
--port VALUE        Imposta la porta HTTP del portale
--profile NAME      Applica stable, balanced o unstable
--skip-apt          Salta installazione pacchetti apt
--no-start          Non avvia subito il servizio
```

## One-line da GitHub

Dopo aver pubblicato il repository:

```bash
curl -fsSL https://raw.githubusercontent.com/andreakys/raspberry-wifi-portal/main/scripts/bootstrap_from_github.sh | sudo bash -s -- https://github.com/andreakys/raspberry-wifi-portal.git main --profile balanced
```

Puoi aggiungere anche SSID, password hotspot e password portale:

```bash
curl -fsSL https://raw.githubusercontent.com/andreakys/raspberry-wifi-portal/main/scripts/bootstrap_from_github.sh | sudo bash -s -- https://github.com/andreakys/raspberry-wifi-portal.git main --ssid Pi-Setup --password 'ChangeMe123!' --portal-password 'CambiaQuestaPassword!' --profile balanced
```

## Aggiornamento

Metodo consigliato per scaricare e installare l'ultima versione da GitHub:

```bash
curl -fsSL https://raw.githubusercontent.com/andreakys/raspberry-wifi-portal/main/scripts/bootstrap_from_github.sh | sudo bash -s -- https://github.com/andreakys/raspberry-wifi-portal.git main --profile balanced
```

Il comando scarica una copia pulita, reinstalla il servizio e conserva `/etc/raspberry-wifi-portal/portal.env`. Il profilo `balanced` aggiorna anche i timer della gestione automatica di `Pi-Setup`.

Se hai conservato il clone originale del repository, puoi in alternativa usare:

```bash
cd /percorso/del/clone/raspberry-wifi-portal
git pull
sudo ./scripts/install.sh --profile balanced
```

Rilanciare `install.sh` direttamente da `/opt/raspberry-wifi-portal` reinstalla la versione gia' presente, ma non scarica aggiornamenti da GitHub.

Le opzioni passate allo script aggiornano solo i valori corrispondenti. Con `--interactive`, premere Invio mantiene i valori gia' configurati.
Se l'aggiornamento non riesce, per esempio perche' manca Internet, lo script ripristina la versione precedente e riavvia il servizio.
Se il file contiene ancora un vecchio titolo di default, come `Raspberry Pi Wi-Fi Setup`, `Wi-Fi Setup` o `Pi Network Manager`, l'installer lo migra a `VT Network Manager`.

Se l'interfaccia non cambia dopo un aggiornamento:

```bash
curl -fsSL https://raw.githubusercontent.com/andreakys/raspberry-wifi-portal/main/scripts/bootstrap_from_github.sh | sudo bash -s -- https://github.com/andreakys/raspberry-wifi-portal.git main --profile balanced
sudo systemctl restart raspberry-wifi-portal.service
```

## Comandi di verifica

```bash
sudo systemctl status raspberry-wifi-portal.service
sudo journalctl -u raspberry-wifi-portal.service -f
```

Dalla versione `1.14.0` il servizio espone anche il riepilogo rete locale su `127.0.0.1:6001`. Per leggere il primo aggiornamento:

```bash
python3 -c "import socket; s=socket.create_connection(('127.0.0.1', 6001)); print(s.recv(4096).decode().strip()); s.close()"
```

La porta e' accessibile soltanto dai programmi eseguiti sullo stesso dispositivo.

## Rimozione

```bash
cd /opt/raspberry-wifi-portal
sudo ./scripts/uninstall.sh
```

La rimozione lascia intatto `/etc/raspberry-wifi-portal/portal.env`.
