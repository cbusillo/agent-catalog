# People: the login and known limits

The [people](../skills/people/SKILL.md) skill's `who.py` sends one name to Launchplane's `POST /people`, which only the Launchplane Seat role may use, and has no other way to look someone up. [Questions to Chris](questions.md) use the same login.

## The login

Both parts are in `~/.config/agent-catalog/launchplane`, beside the seat's [settings file](seat.md):

- **`address`** belongs to the machine: one line, such as `https://launchplane.example`. The script accepts plain `http://` only for this machine itself, such as `http://localhost:8080`, because the key would otherwise travel in plain text.
- **`PATH.key`** belongs to one seat: one line with that seat's own Launchplane key. `PATH` is where the seat's checkout, from `AGENT_SEAT`, is in the home folder: a seat started in `~/Code/example-shop` uses `launchplane/Code/example-shop.key`. So no two seats share a key file. A seat outside the home folder can have no login. Without a login, the script names the exact file.

Chris decides which seat gets a login. The person puts the key there and runs `chmod 600` on it. The script refuses a key file that others on the machine may read.

- **Found, not listed.** The key's place follows from the seat, so no setting names it, and a seat never reaches another's by mistake. The seat's `settings.json` stays at its four folders, and a new key works in a session that is already open. A start reads both parts only for [the chat](seat.md#the-chat): a seat without a login starts as before.
- **A builder uses its seat's key.** The launcher passes `AGENT_SEAT` on, so Launchplane sees the seat that answers for the builder. In three weeks of the old catalog's sessions, builders looked people up themselves, mostly for a GitHub name in the middle of their work, where asking the seat would have ended their turn.
- **No seat, no login.** A session without `AGENT_SEAT`, such as a plain `claude`, gets no answer. The script does not take the current folder for a seat, because that could be another seat's key.

## Known limits

- **One user account.** All seats run as the same person on the machine, so file permissions do not keep one seat from opening another's key. The script and the skill only never do.
- **No proxy.** The script ignores proxy settings in the environment and follows no redirect, so the key goes only to the address in the file.
- **15 seconds.** After 15 seconds without a reply, the script says Launchplane did not answer. It does not try again.
