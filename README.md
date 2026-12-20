# Blanket Run

A shared board for volunteers who move donated blankets and jackets to night shelters.

It is for one moment: a volunteer with a scooter at 9 PM on a cold night, choosing where to go. The board tells them which bundle to pick up, where to take it, and that nobody else is already carrying it.

Built for [Winter Hacks](https://www.wemakedevs.org/aws/winter) by WeMakeDevs with AWS Builder Center.

| Screen | Who sees it | What they do |
|---|---|---|
| Board | Everyone, no sign-in | See stock, needs, who is carrying what, and the stock sum |
| My run | A volunteer, signed in with their name and PIN | Claim a bundle or part of one, see their stops in the shortest order from where they are, pick up, accept a change of plan, deliver, deal with leftovers |
| My shelter | A shelter contact, signed in with the shelter's PIN | Raise or lower what they need |
| My collection point | A coordinator, signed in with the point's PIN | Add donations, which are packed into bundles of 5, and recount every record |

A browser tab is signed in as one profile at a time. It shows the board and that profile's own dashboard. The other two dashboards are not in its menu, and their addresses lead back to its own.

Volunteers, shelters and collection points can each sign up on the Sign in screen, with a name and a PIN of their own.

## Run it on Windows

You need Python 3.13 and Docker Desktop (open and running). You do not need an AWS account.

In PowerShell, from this folder, the first time:

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements-dev.txt
```

Every time:

```powershell
docker compose up -d
.\.venv\Scripts\python local\server.py
```

Open http://localhost:8080. The board needs no sign-in. For anything else, choose Sign in and say whether you are a volunteer, a shelter or a collection point:

- The sample night has eight volunteers, five shelters and four collection points. Every sample account has the PIN `2026`, and in demo mode the sign-in form says so.
- You can also sign up as a new volunteer, shelter or collection point, with your own name and PIN. A new place says which part of town it is in, and starts with nothing asked for and nothing in stock.
- To be two people at once, such as a volunteer and a shelter, open two tabs and sign in as a different one in each.

To open it from a phone on the same Wi-Fi, start the server with `--host 0.0.0.0` and go to `http://<laptop address>:8080`. Windows may ask to allow it through the firewall. Anyone on that Wi-Fi can then see the board, and changing anything still needs a PIN. On a laptop the page is plain HTTP, so only do this on Wi-Fi you trust.

To see claims run out quickly, set a shorter time before starting the server:

```powershell
$env:CLAIM_MINUTES = "1"
```

Data is kept in memory. `docker compose down` clears it. So does "Reset sample data" at the bottom of the page, which asks for the organiser PIN. On a laptop that is the `ORGANISER_PIN` line in [local/sam-env.json](local/sam-env.json). The values in that file are for a laptop only.

## Run it through AWS SAM

This runs the real Lambda functions from `template.yaml` in Docker, on your own machine. It needs [SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html), AWS's open-source tool, but no AWS account.

After the first-time setup above:

```powershell
docker compose up -d
.\.venv\Scripts\python local\server.py --prepare-only
sam local start-api
```

Open http://localhost:3000/index.html. The first page takes about a minute, while SAM downloads the Lambda image. After that each action takes a second or two.

The options are in [samconfig.toml](samconfig.toml). SAM runs one call to a function at a time, so use the tests below to see 50 claims arrive together.

## Put a demo on the internet

This part is optional. For a link that anyone can open, the [Dockerfile](Dockerfile) packs the app and DynamoDB Local into one container, and [render.yaml](render.yaml) describes it for the free plan of [Render](https://render.com).

It is the same Python code and the same DynamoDB Local as on a laptop, started by [local/container.py](local/container.py). It is not a deployment on AWS: Lambda, API Gateway and SAM play no part in that container. What it has from AWS is DynamoDB Local and boto3, AWS's open-source Python SDK.

1. Push this repository to GitHub.
2. In Render, choose New, then Blueprint, and pick the repository. Render reads `render.yaml`, builds the image and makes up the two secrets itself.
3. Open the address Render gives you. To reset the sample data, copy `ORGANISER_PIN` from the service's Environment page in Render.

What to expect on the free plan:

- It goes to sleep after 15 minutes without visitors. The next visit can take two minutes, and starts a fresh sample night, because the data is kept in memory.
- It gets a tenth of a processor, so an action takes about a second.
- The container will not start with the secrets from `local/sam-env.json`, because those are published with the code.

To try the same container on your own machine:

```powershell
docker build -t blanket-run-public .
```

```powershell
docker run --rm -p 127.0.0.1:8091:10000 -e SESSION_SECRET="any-32-or-more-characters-of-your-own" -e ORGANISER_PIN="your-own-pin" blanket-run-public
```

Then open http://localhost:8091.

## Run the tests

```powershell
docker compose up -d
.\.venv\Scripts\python -m pytest -v
```

There are 173 tests. They run against a real DynamoDB Local, in a separate table, and take about four minutes.

- [tests/test_plan.py](tests/test_plan.py): the nine tests from our plan, including 50 volunteers claiming one bundle at the same moment.
- [tests/test_corner_cases.py](tests/test_corner_cases.py): one test for each awkward moment in the table below.
- [tests/test_more.py](tests/test_more.py): imitated DynamoDB conflicts, bad input, the API routes, and twelve people acting at once while shelters keep changing their needs.
- [tests/test_sign_in.py](tests/test_sign_in.py): tokens that are forged, edited or out of date, every changing route refusing people who are not signed in or have the wrong role, lock-outs, the organiser, and sign-up for volunteers, shelters and collection points, including a claim race and a change of plan at places that have just signed up.
- [tests/test_roads_and_history.py](tests/test_roads_and_history.py): road distances, a board that reads no more records at the end of the night than at the start, and the full recount.
- [tests/test_route.py](tests/test_route.py): runs the 45 JavaScript tests in [tests/route.test.js](tests/route.test.js) for the volunteer's route, described below. They check the order against every possible order in 600 random towns, and cover every kind of run, one-way roads, places with no position, and every answer a browser's location service can give. This needs Node.js 20 or newer and installs nothing. Without Node.js, pytest skips it and says so. On their own: `node --test tests/route.test.js`.

After every step, the tests check the raw records against the rules: nothing lost, one run per bundle on the road, each shelter's count adding up, and the full recount agreeing with the board.

## How a claim works

A claim is one DynamoDB transaction (`TransactWriteItems`). These happen together or not at all:

1. The bundle becomes claimed, only if it is still available.
2. The shelter's "still needed" count goes down, only if enough is still needed.
3. The run is created.

The same transaction also writes a log entry and remembers the tap's request ID.

If DynamoDB cancels it, nothing has changed. A cancelled claim does not always mean the bundle is gone: two people claiming different bundles for the same shelter can collide on the shelter's record. So the code never guesses. It reads the records again, then either tries again or gives the real reason, such as "Zoya claimed this bundle first", with the next best bundle.

If a shelter needs fewer than a bundle holds, the volunteer claims only that many. The same transaction puts the rest back in stock as a new bundle with its own tag, so nothing waits for a shelter that happens to need exactly 5.

## When a shelter's needs change mid-route

1. The shelter lowers its total. "Still needed" may go below zero, which means too much is on the way.
2. Runs heading there are flagged until the excess is covered. Volunteers who have not picked up yet are flagged first, then the newest.
3. The flag is worked out from the records on every read and never stored, so it cannot be out of date. If the shelter raises its total again, the flag is gone.
4. The volunteer sees what changed and where the spare items can go: a shelter that can take all of them if there is one (the nearest by road), otherwise the one that can take the most.
5. Only the spare part moves. If a shelter now wants 7 and 10 are coming, 3 are sent elsewhere and it still gets 7. A load that is split becomes two runs, in one transaction.
6. The page sends the amount the volunteer saw. If either shelter changed again before the tap, the move is refused and the screen shows the new suggestion.
7. Every run has a version number, so a reroute and a delivery at the same moment cannot both go through.

## Awkward moments

| What happens | What the app does |
|---|---|
| Two volunteers tap Claim on one bundle at the same moment | One gets it. The other is told who has it and is offered the next best bundle. Tested with 50 at once. |
| Two volunteers each want part of the same bundle | One gets their part. The other is offered what was left behind. |
| The same tap arrives twice on a weak network | Each tap has a request ID. The repeat gets the first answer back and changes nothing. |
| Both copies of that tap arrive in the same instant | One does the work. The other is told what the first was told, not that the run "changed" under it. |
| A volunteer taps Claim again on a bundle they already hold | Nothing changes, and the page shows their run. |
| A claim is never picked up | After 45 minutes it is released the next time anyone opens the board or needs that bundle. |
| Someone claims a bundle that was delivered a moment ago | Refused with "already delivered", and offered the next best bundle. |
| A shelter lowers its need at the moment someone claims for it | Either the claim is refused because nothing is needed, or it goes through and is flagged at once. Never a silent extra. |
| A shelter lowers its need while several loads are coming | Only as many loads as are spare are flagged, starting with volunteers who have not set off. |
| No other shelter wants the spare items | The volunteer is told so, and can hand over what the shelter will take or bring the items back. |
| Two redirected volunteers are offered the last place at another shelter | One gets it. The other is refused and sees a new suggestion. |
| The second shelter lowers its need too | The run is flagged again and can be sent to a third. |
| A shelter tries to lower its total below what has arrived | Refused, with the number already delivered. |
| A shelter lowers its need at the moment of delivery | The delivery always counts. The shelter's change is refused if it is now below what arrived. |
| A shelter takes fewer than the volunteer brought | The rest stays "on the road" as leftovers with that volunteer. They can go on to another shelter or back to the collection point. They are not shown as stock until they are really back. |
| Someone acts on a screen that is out of date | Refused with "this run changed", and the screen refreshes. |
| Another volunteer tries to act on your run | Refused. Who you are comes from your sign-in, so writing someone else's name in the request changes nothing. |
| Someone tries PIN after PIN | After five wrong PINs the account is locked for five minutes, even for the right PIN. |
| Two people sign up with the same name at the same moment | One gets the name. The other is asked to add an initial. |
| Two shelters, or two collection points, sign up with the same name at the same moment | One gets the name. The other is asked to add the street or the part of town. |
| A shelter or collection point signs up in the middle of the night | It is on the board at once, with a position, so "nearest other shelter" and "next best bundle" include it. |
| Someone keeps using a sign-in from before a reset | Refused, and the page asks them to sign in again. |
| The organiser resets the sample night while people are in the middle of a tap | Everyone is signed out first, so nothing new can start. Then the table is wiped until a whole look finds nothing left, and the sign-ins are loaded last. What comes out is one whole sample night. |
| Two resets are pressed at the same moment | One runs. The other is told a reset is already under way, so the sample night is not loaded twice. |
| A recount is asked for in the middle of a delivery | A sum that looks wrong is counted again, and believed only when two counts find the same records. A busy moment is reported as busy, not as stock gone missing. |
| The board answers slowly on a weak signal | The page asks for one board at a time and uses the answer when it comes, however late. It never throws a slow answer away for the next one. |
| Real DynamoDB cancels a write because two transactions collided | Read again and retry for up to 8 seconds, then say the board is busy. Nothing is half-written. |

## Who can do what

The board is public. Every change needs a sign-in, and the API works out who you are from a signed token, never from a name written in the request.

| Who | Signs in with | Can |
|---|---|---|
| Volunteer | Their name, and a PIN they chose when signing up | Claim, pick up, reroute, deliver and cancel their own runs |
| Shelter contact | The shelter and its PIN | Change that shelter's needs |
| Coordinator | The collection point and its PIN | Add donations at that point, and run the full recount |
| Organiser | The organiser PIN, set when the app is started or deployed | Reset the sample data (demo mode only). The API also lets the organiser run the full recount, but the page offers that button only on a collection point's dashboard |

- A PIN is kept only as a salted PBKDF2-SHA256 hash, 200,000 rounds.
- Five wrong PINs in a row lock that account for five minutes, so a short PIN cannot simply be tried until one fits. A wrong PIN and an unknown name get the same answer.
- Signing in gives a token that lasts 12 hours. It is signed with HMAC-SHA256, using a secret only the Lambda functions have. It is also tied to the account, so it stops working when the account is removed or its PIN changes. A reset signs everyone out.
- The page keeps the token for that browser tab only, and forgets the PIN as soon as it has been sent.
- New volunteers, shelters and collection points sign up on the Sign in screen. If the organiser sets a join code, they all need it.
- A place that signs up chooses its part of town from a list, and is put at the middle of that part. Its ID comes from its name, so a name can be taken only once.
- One sign-in opens one dashboard. A volunteer's token cannot change a shelter's needs or add donations, a shelter's token cannot claim or add donations, and so on: the API answers 403, whatever the page shows.

The code is in [backend/auth.py](backend/auth.py) and uses only Python's standard library.

## The rule that proves it

> Items donated = items in stock + items on the road + items delivered

The board shows this sum live. Its three parts come from different records: a running total that only donations add to, the bundles that are live right now, and each shelter's count of what it has received. If they ever disagree, the board says so. If records are moving at that instant, it counts again first, so it never raises a false alarm.

Finished runs and delivered bundles move to a history part of the table, in the same transaction that finishes them. So the board reads only what is live, and costs the same at the end of a long night as at the start. A test checks this: the board reads exactly as many records after 50 deliveries as after 10.

"Recount every record" on a collection point's dashboard is the slow check, done only when someone asks. It adds up every donation and every bundle since the first, history included, and compares the result with the board. Like the sum on the board, it is several reads, so a sum that looks wrong is counted again and believed only when a second count finds exactly the same records.

## Distances

Distances between the sample places are driving distances. [local/roads.py](local/roads.py) measured them once with [OSRM](https://project-osrm.org/) on OpenStreetMap data and saved them in [backend/roads.json](backend/roads.json). Nothing is looked up while the app runs.

In the sample city a road is between 1.15 and 2.06 times the straight line, so the nearest shelter on the map is not always the nearest to drive to. Suggestions use the road figure. For a place with no measured distance, the app falls back to a straight line and says "in a straight line".

## A volunteer's route

On My run a volunteer says where they are: either the device's own location, or a collection point or shelter chosen from a list. The page then does three things.

- It lists every stop left on their bundles in the shortest order from there, with the distance of each leg, the total, and the time each claim runs out.
- It puts their bundles' cards in that order, with anything waiting for a choice first.
- It lists the collection points that have stock nearest first.

The order is worked out in the browser, by [frontend/route.js](frontend/route.js). The API is not involved, and no routing service is called.

- A bundle is collected before it is handed over. Bundles for the same place are one stop.
- A bundle that is waiting for the volunteer's choice, after a change of plan or with leftovers that another shelter could take, is left out and the page says so. It joins the order once they choose.
- With up to 12 places, every possible order is weighed, using the Held-Karp method, so the order shown is the shortest by the distances shown. With more, the page goes to the nearest allowed stop each time, and says that the order may not be the shortest.
- Of two equally short orders, it takes the one whose next stop is nearer.

Legs between places use the road figure where one has been measured. From the volunteer's own position a leg is a straight line. Within 150 m of a collection point or shelter, the volunteer is taken to be at it, and its measured roads are used. A place chosen from the list moves on by itself when the volunteer marks a bundle picked up, handed over or brought back there.

The location stays in the browser. It is not sent to the API and it is not stored. Only the choice, "my location" or which place, is kept for the tab. The page follows the device only while My run is open, and stops when the volunteer signs out. If the browser refuses, finds nothing, takes too long, or gives a reading that is rough or old, the page says which, and the list of places still works.

## Where AWS fits

| Service | Job |
|---|---|
| DynamoDB | Holds every record and decides who wins a claim |
| Lambda (Python 3.13) | One function per action: [backend/handlers.py](backend/handlers.py) |
| API Gateway (HTTP API) | Gives the page an address to call, and limits the request rate |
| Amplify Hosting | Serves the [frontend](frontend) folder |
| AWS SAM | Describes the table, API and functions in [template.yaml](template.yaml) |

On a laptop, `sam local start-api` runs the same functions in Lambda's own container image, with DynamoDB Local as the database. [local/server.py](local/server.py) is a quicker way to run them without SAM: it reads its routes and table from `template.yaml` and calls the same handlers.

**It is deployed.** The page is on Amplify Hosting at https://blanket-run-tsi0qj.amplify.app and calls the API in `ap-south-1`. On every push to `main`, [.github/workflows/pipeline.yaml](.github/workflows/pipeline.yaml) runs the tests, builds and packages with SAM, deploys a testing stack, checks that stack's board and its CORS answer, and then deploys the production stack.

To deploy a copy of your own, with your own AWS account and SAM CLI installed:

1. `sam build`, then `sam deploy --guided`. It asks for:
   - `SessionSecret`: a long random string, 32 characters or more, that signs the sign-in tokens. Do not reuse the one in `local/sam-env.json`.
   - `OrganiserPin`: 8 characters or more.
   - `JoinCode`: optional. If set, new volunteers, shelters and collection points must type it to sign up.
   - `DemoMode`: `true` if you want the sample night. The page then shows the sample PIN.
2. Put the `ApiUrl` it prints into `frontend/config.js`.
3. Upload the contents of the `frontend` folder to Amplify Hosting. The page is plain files: there is no `package.json` and nothing to build. If you connect the repository instead of uploading, set the root directory to `frontend` and leave the install and build commands empty.
4. Deploy again with `WebOrigin` set to the Amplify address.
5. In demo mode, press "Reset sample data" and type the organiser PIN to load the sample night.
6. Run the check described under Known limits.
7. Run `sam delete` when you no longer need it.

A stack without `DemoMode` starts with no shelters and no collection points. They sign up on the Sign in screen, as volunteers do.

## Known limits

- **The retry has not been watched against real DynamoDB.** The app runs on AWS, but DynamoDB Local never cancels a transaction because two of them collided, and real DynamoDB does. Our retry test imitates those conflicts, and nobody has yet raced a crowd against the deployed table to see the real ones. [local/aws_check.py](local/aws_check.py) is ready for that: with AWS credentials it makes its own table, runs the claim races, prints how many real conflicts were retried, and deletes the table.

  ```powershell
  .\.venv\Scripts\python local\aws_check.py --region ap-south-1
  ```

- **Sign-in is our own, not Amazon Cognito.** It is short enough to read in one sitting, but a real drive should use a managed service. The signing secret is a stack parameter, not a Secrets Manager secret. There is no screen to change or recover a PIN. Someone who knows a volunteer's name can keep them locked out, five minutes at a time, by typing wrong PINs.
- **Nobody checks a place that signs up.** The join code is the only gate. There is no screen for the organiser to approve, rename or remove a shelter or collection point, and a reset of the sample data removes the ones that signed up.
- **A place that signs up has a rough position.** It is the middle of the part of town it chose, from a fixed list of nine parts of Lucknow, and its distances are straight lines.
- Road distances exist only for places that have been measured. They are distances, not travel times, and know nothing about traffic.
- **A volunteer's route goes by distance and nothing else.** It does not know the traffic, how much one volunteer can carry at once, or which claim runs out first. It shows each claim's deadline beside its stop, so the volunteer can judge. Away from any collection point or shelter, the leg from the volunteer's own position is a straight line, while the legs after it are by road.
- **The route has not been ridden on a phone.** The location was tested in a browser against an imitation of the location service that gave every answer a real one can, and against a real browser that refuses. Nobody has yet carried it round Lucknow.
- Nothing times out a bundle after it has been picked up. If a volunteer never delivers or returns it, it stays "on the road". The board shows when it was picked up, so a coordinator can chase it.
- When a bundle is split, someone has to write the new tag on the part that was split off. The app says which tag, but cannot check that it was done. If a claim for part of a bundle is given up, or runs out, before it is picked up, the board keeps the two parts as two bundles with two tags, while on the shelf they are still one bundle under the old tag. The counts stay right. The labels need a person.
- **The count of wrong PINs can be outrun by a burst.** Guesses sent in the same instant are all checked before the lock lands, so a burst gets as many tries as arrive together, not five. On AWS, API Gateway's limit caps a burst at 40. The demo container has no such limit.
- **A reset is not one step.** It signs everyone out, waits half a second for requests already under way, wipes, and reloads. A request that was under way for longer than that could still land on the fresh night. It would be one consistent extra donation or request, not a broken count.
- The board reads every live record on each refresh, and the page refreshes every 4 seconds. That suits one city's night. A much larger drive would need paging or pushed updates.
- The demo container has nothing that limits how fast requests may come. On AWS that is API Gateway's job.

## Credits

Data and tools from other people:

- The road distances in `backend/roads.json` were computed by the public [OSRM](https://project-osrm.org/) demo server (OSRM is under the BSD 2-Clause licence) from map data © [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors, available under the Open Database Licence.
- Tools this runs on, none of them copied into this repository: boto3 and AWS SAM CLI (Apache 2.0), DynamoDB Local (AWS's DynamoDB Local licence agreement), pytest and PyYAML (MIT), cfn-lint (MIT-0). The demo container is built on the official Python image (PSF licence) with OpenJDK (GPL 2 with the Classpath exception).
