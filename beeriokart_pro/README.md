# beeriokart_pro

For simultaneous tournament races, select **2 Switches** and **All with
capture**, then [start one watcher per Switch](../capture_host/README.md#running-two-switches-at-once).
The run sheet advances each console independently. Only confirmed races
count toward standings.

## Tournament dashboard

Set 2–6 races per heat and 2–6 for the Grand Final independently.
When advancing, pick the Switch and confirm the final race count alongside
the controller order. Existing tournaments keep their original race counts.

Open **Dashboard** on a tournament to pin it, or use `/dashboard` to follow
the newest one. The display updates automatically. During the group stage,
desktop shows the live panels and every confirmed race on one screen. Each
results table lists tracks in race order, with each driver's finish and
points earned or DQ in controller order.

The Grand Final opens on a starting grid of the finalists and their heat
stats. The first confirmed final race brings up the latest winner, the
final's results and the championship standings. Only final points count
toward the title, and players level on points and wins share a place. The
group tables step aside for the final on desktop. Phones stack everything
vertically and keep them.

Each numbered wheel tracks a Switch. **Active** means a watcher is on the
current heat. **Standby** means it is checking in between assignments.
**Offline** means no fresh heartbeat on a capture Switch for 15 seconds.
**Manual** marks a Switch set up for hand entry. A watcher that drops out
mid-heat also shows **Capture offline** on that Switch's panel. The
dashboard checks every five seconds. Its own server connection appears
next to the clock.

With [item review enabled](../capture_host/README.md#post-race-item-estimates),
the header shows queued, active and failed reviews. The crowned dashboard
lists estimated leaders for items used, red shells thrown and red shell
hits taken across confirmed races with completed reviews. Ties share
the lead. Open **Items** on an individual race to inspect its events.

### Awards and crowning

Select **Crown Champion** and confirm the choice or settle a tie. The
tournament page and dashboard play the same awards show, then reveal the
champion automatically. A short intro leads into 4.2 seconds per award.
The host can **Skip to champion**. Refreshing rejoins the show in progress.
The server keeps the chosen champion even if the host closes the page.
If someone changes a confirmed Grand Final result during the preshow,
the show stops. Check the standings and start crowning again. After
the reveal, use **Undo Crown** to change the champion.

The show uses confirmed heats and finals available when it starts. For
the fullest show, wait for the item reviews to finish first. Later results
update the awards widget under the podium without replaying the show.
It rotates on a TV and lists every award on a phone. Tied players share
an award. Categories without a qualifying result are omitted.

- **Most Wins** counts first-place finishes. If nobody wins against the
  computer, **Road Warrior** counts completed races instead.
- **Unfinished Business** counts races with drink deductions per player,
  regardless of the number of points deducted.
- **Downward Spiral** compares each racer's first and last full sets of
  laps on the same course with the same lap count. Biggest percentage
  increase in average lap time wins.
- With item review, **Public Enemy #1** counts hits taken from any item.
  **Red Shell Dealer**, **Shell Magnet**, and **Blue Shell Victim** count
  red shells thrown, red shell hits taken, and blue shell hits taken.
  **Banana Bandit**, **Speed Junkie**, **Golden Child**, and **Frequent
  Flyer** count banana drops, mushrooms used, stars activated, and Lakitu
  rescues.
- **Comeback Kid** measures the biggest gain from a sampled position to
  the official finish in a single race. **Front Runner** totals time
  between consecutive first-place readings no more than four seconds apart.
  All awards based on footage are estimates and never change scores.

## Sign-in (Cloudflare Access SSO)

There are no passwords. The app sits behind a Cloudflare Access (Zero
Trust) application, which handles the Google sign-in. Every request
Access lets through carries a signed JWT (`Cf-Access-Jwt-Assertion`
header / `CF_Authorization` cookie). The app checks that JWT against
the team's public keys, the application's AUD tag and the issuer, then
signs the user in by the email in it. A request that never went through
Access, for example one sent straight to the LAN port, has no valid JWT,
so nobody gets signed in.

| Variable | Meaning |
| --- | --- |
| `CF_ACCESS_TEAM_DOMAIN` | e.g. `yourteam.cloudflareaccess.com` |
| `CF_ACCESS_AUD` | The Access application's AUD tag. Comma-separate several if more than one application fronts the app. |
| `ADMIN_EMAILS` | Comma-separated emails that are always admins. Use it to bootstrap the first admin. |
| `NEW_USER_ACCESS` | What a first-time sign-in gets: `none` (default, waits for an admin), `stats` or `kart`. |
| `AUTH_DEV_EMAIL` | Local development only. Used when Access isn't configured: every request is treated as this user. Never set it on a deployed instance. |

If the Access variables are missing, the app fails closed: nobody is
signed in.

### Access levels

* **Pending**: signed in, but an admin hasn't granted any access yet.
  They see their account page only.
* **Stats**: the stats, player and read-only tournament/night pages.
* **Kart + stats**: everything above, plus running sessions,
  tournaments and nights.
* **Admin**: everything, plus the **USERS** page (set each user's access
  and admin flag, and link them to a racer) and **SETTINGS** (capture
  token, auto-confirm, celebration style).

Everyone has an account page (👤 in the navbar), where they can set a
display name and pick the racer they are. After sign-in, stats users who
are linked to a racer land on their own player page.

### Notes

* **Logout** goes to `/cdn-cgi/access/logout`, which ends the Access
  session.
* The **capture host** API (`/api/capture/*`) still authenticates with
  `X-Capture-Token` and never needs SSO. If the watcher reaches the app
  through the Cloudflare hostname rather than the LAN, give it a bypass
  or service-token policy in Access for `/api/capture/*`.
* Removing a user on the USERS page only resets them. To keep someone
  out, remove them from the Access policy.

## Read-only export

Scripts can read a night's data without signing in, using the export
token from the capture settings (admins only) in an `X-Export-Token`
header. It is separate from the capture token and cannot change anything.

- `GET /api/export`: every tournament, casual night and plain session
- `GET /api/export/tournaments/<id>`: the overview plus every session,
  with places, laps, finish times, penalties and standings per race
- `GET /api/export/sessions/<id>`: one session
- `GET /api/export/captures/<race id>.jpg`: the frame a race was read from

Use the app's LAN address: the public name goes through Cloudflare
Access. Video clips are not here; they stay on the watcher's machine.

## Race review and penalties

The session's **Review** button lets a host correct an unknown track or
finishing order and mark missing lap and finish times as **N/A**. The
watcher reports the expected lap count when timing is enabled. Update
the watcher and app together.

Use **🍺 Penalties** on a race to subtract whole points for an unfinished
beer. Enter the amount to take off each player's score. Clear it to undo
the deduction. You can also enter deductions when adding or reviewing a
race. A deduction can take a score below zero and leaves the finish and
win count intact. Existing penalty notes carry no point value.
If another host saved a deduction while you were editing, reopen the
race to see the latest amounts before saving your changes.

After crowning the champion, the tournament dashboard shows the fastest
and slowest timed laps on each track and totals unfinished beers and
points deducted by player. It includes confirmed group and final races.
Long lists rotate on a monitor and appear in full on phones.
