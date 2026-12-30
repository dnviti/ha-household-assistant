# Household Assistant

This app keeps the archive of the household and runs the assistant. You use it through the **Household Assistant** integration.

## Start

1. Install the integration from HACS: add `https://github.com/dnviti/ha-household-assistant` as a custom repository.
2. Install and start this app. The first start takes about a minute.
3. In **Settings > Devices & services** Home Assistant shows **Household Assistant** among the discovered devices. Press **Add** and choose
   the provider of the model (Mistral or Google Gemini) with its API key.

There is nothing to configure here: every setting is in the integration.

## What it needs

- Up to 2 GB of memory while people are chatting, 1 GB of disk for the installation, plus your photos and documents.
- The internet, for the provider of the model.

## Data and backup

Everything is in the data folder of the app: database, attachments, conversations, token and certificate. Home Assistant backups include
it. The app stops for a few seconds during the backup, so that the copy is consistent. Restoring the backup brings everything back, and
the integration reconnects by itself.

## Deleting everything

Uninstalling the app **always** deletes its data at once: archive, conversations, attachments and token. If you may need them again, make a
backup first. To leave no trace, also remove the integration in **Settings > Devices & services**, and delete the Home Assistant backups that
include the app: they still hold a copy.

## Network

No port is open on your network. Home Assistant reaches the server inside its own network, with a token and a pinned certificate.

To use the server from another Home Assistant, open port 8765 in **Network**. Token and fingerprint to type there are printed by this command. It
needs a shell with access to Docker: the console of the host (`login`), or an SSH app with protection mode turned off.

```bash
docker exec $(docker ps -qf name=household_assistant) household-pairing
```

The address is that of this computer, with the port you chose.

## Problems

- **The device is not discovered**: install the integration first, then restart the app and look at its log.
- **"The database does not start"** in the log: usually the disk is full.
- Messages and answers are never written in the log.

More in the [documentation of the server](https://github.com/dnviti/ha-household-assistant/blob/main/docs/server.md).
