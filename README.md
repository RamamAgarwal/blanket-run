# Blanket Run

A shared board for volunteers who move donated blankets and jackets to night shelters.

It is for one moment: a volunteer with a scooter at 9 PM on a cold night, choosing where to go. The board tells them which bundle to pick up, where to take it, and that nobody else is already carrying it.

Built for [Winter Hacks](https://www.wemakedevs.org/aws/winter) by WeMakeDevs with AWS Builder Center.

| Screen | Who uses it | What they do |
|---|---|---|
| Board | Everyone | See stock, needs, who is carrying what, and the stock sum |
| My run | Volunteer | Claim a bundle or part of one, pick it up, accept a change of plan, deliver, deal with leftovers |
| Shelter | Shelter contact | Raise or lower what they need |
| Collection point | Coordinator | Add donations, which are split into bundles of 5 |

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

Open http://localhost:8080. To be two volunteers at once, open two tabs and pick a different name in each.

To open it from a phone on the same Wi-Fi, start the server with `--host 0.0.0.0` and go to `http://<laptop address>:8080`. Windows may ask to allow it through the firewall. Anyone on that Wi-Fi can then use it.

To see claims run out quickly, set a shorter time before starting the server:

```powershell
$env:CLAIM_MINUTES = "1"
```

Data is kept in memory. `docker compose down` clears it, and so does "Reset sample data" at the bottom of the page.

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

## Run the tests

```powershell
docker compose up -d
.\.venv\Scripts\python -m pytest -v
```

There are 99 tests. They run against a real DynamoDB Local, in a separate table, and take about two minutes.

- [tests/test_plan.py](tests/test_plan.py): the nine tests from our plan, including 50 volunteers claiming one bundle at the same moment.
- [tests/test_corner_cases.py](tests/test_corner_cases.py): one test for each awkward moment in the table below.
- [tests/test_more.py](tests/test_more.py): imitated DynamoDB conflicts, bad input, the API routes, and twelve people acting at once while shelters keep changing their needs.

After every step, the tests check the raw records against the rules: nothing lost, one run per bundle on the road, and each shelter's count adding up.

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
4. The volunteer sees what changed and where the spare items can go: a shelter that can take all of them if there is one (the nearest), otherwise the one that can take the most.
5. Only the spare part moves. If a shelter now wants 7 and 10 are coming, 3 are sent elsewhere and it still gets 7. A load that is split becomes two runs, in one transaction.
6. The page sends the amount the volunteer saw. If either shelter changed again before the tap, the move is refused and the screen shows the new suggestion.
7. Every run has a version number, so a reroute and a delivery at the same moment cannot both go through.

## Awkward moments

| What happens | What the app does |
|---|---|
| Two volunteers tap Claim on one bundle at the same moment | One gets it. The other is told who has it and is offered the next best bundle. Tested with 50 at once. |
| Two volunteers each want part of the same bundle | One gets their part. The other is offered what was left behind. |
| The same tap arrives twice on a weak network | Each tap has a request ID. The repeat gets the first answer back and changes nothing. |
| A volunteer taps Claim again on a bundle they already hold | Nothing changes, and the page shows their run. |
| A claim is never picked up | After 45 minutes it is released the next time anyone opens the board or needs that bundle. |
| A shelter lowers its need at the moment someone claims for it | Either the claim is refused because nothing is needed, or it goes through and is flagged at once. Never a silent extra. |
| A shelter lowers its need while several loads are coming | Only as many loads as are spare are flagged, starting with volunteers who have not set off. |
| No other shelter wants the spare items | The volunteer is told so, and can hand over what the shelter will take or bring the items back. |
| Two redirected volunteers are offered the last place at another shelter | One gets it. The other is refused and sees a new suggestion. |
| The second shelter lowers its need too | The run is flagged again and can be sent to a third. |
| A shelter tries to lower its total below what has arrived | Refused, with the number already delivered. |
| A shelter lowers its need at the moment of delivery | The delivery always counts. The shelter's change is refused if it is now below what arrived. |
| A shelter takes fewer than the volunteer brought | The rest stays "on the road" as leftovers with that volunteer. They can go on to another shelter or back to the collection point. They are not shown as stock until they are really back. |
| Someone acts on a screen that is out of date | Refused with "this run changed", and the screen refreshes. |
| Another volunteer tries to act on your run | Refused. |
| Real DynamoDB cancels a write because two transactions collided | Read again and retry for up to 8 seconds, then say the board is busy. Nothing is half-written. |

## The rule that proves it

> Items donated = items in stock + items on the road + items delivered

The board shows this sum live. The two sides come from different records: donations are written once and never edited, while bundles change with every action. If they ever disagree, the board says so.

## Where AWS fits

| Service | Job |
|---|---|
| DynamoDB | Holds every record and decides who wins a claim |
| Lambda (Python 3.13) | One function per action: [backend/handlers.py](backend/handlers.py) |
| API Gateway (HTTP API) | Gives the page an address to call, and limits the request rate |
| Amplify Hosting | Would serve the [frontend](frontend) folder |
| AWS SAM | Describes the table, API and functions in [template.yaml](template.yaml) |

On a laptop, `sam local start-api` runs the same functions in Lambda's own container image, with DynamoDB Local as the database. [local/server.py](local/server.py) is a quicker way to run them without SAM: it reads its routes and table from `template.yaml` and calls the same handlers.

**This has not been deployed.** The template passes `sam validate --lint`, builds with `sam build`, and runs with `sam local start-api`. To deploy, with your own AWS account and SAM CLI installed:

1. `sam build`, then `sam deploy --guided`. Set `DemoMode` to `true` if you want the sample data.
2. Put the `ApiUrl` it prints into `frontend/config.js`.
3. Upload the contents of the `frontend` folder to Amplify Hosting.
4. Deploy again with `WebOrigin` set to the Amplify address.
5. Run `sam delete` when you no longer need it.

There is no screen for adding shelters, collection points or volunteers, so a stack without `DemoMode` starts empty.

## Known limits

- **No login.** People pick their name from a list, so anyone can act as anyone. A real drive would need sign-in first.
- In demo mode, anyone with the address can reset the data.
- Nothing times out a bundle after it has been picked up. If a volunteer never delivers or returns it, it stays "on the road". The board shows when it was picked up, so a coordinator can chase it.
- When a bundle is split, someone has to write the new tag on the part that was split off. The app says which tag, but cannot check that it was done.
- Distances are straight lines, not roads.
- DynamoDB Local does not raise the transaction conflicts that real DynamoDB does. Our retry test imitates them, so retrying has not been seen against real AWS.
- The board reads every record each time. That is fine for one city's drive, but a much larger one would need paging.
