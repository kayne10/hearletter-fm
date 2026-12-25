# Hearletter FM

Hearletter FM turns forwarded email newsletters into a private, podcast-like morning audio briefing.

## Architecture

Serverless and event-driven on AWS: two Lambdas, two SQS queues, and S3 as the system of record.
Newsletter sources, editorial priorities, and the local weather and snow segment are managed in
[config/briefing.json](config/briefing.json). The full design is in
[docs/briefing-pipeline.md](docs/briefing-pipeline.md).

```mermaid
flowchart TD
    you(["You forward newsletters<br/>listen@beta.hearletter.fm"])

    subgraph ingest["Ingest"]
        ses["SES inbound<br/>receipt rule"]
        raw[("S3 raw-email<br/>raw MIME")]
        rawq[["SQS raw-email<br/>batched, 60s window"]]
    end

    subgraph build["Build the script"]
        builder["briefing-builder Lambda<br/>parse, clean, stage, write script"]
        inbox[("S3 processed<br/>inbox/ staged newsletters")]
        settleq[["SQS settle<br/>delayed 3 min"]]
        scripts[("S3 processed<br/>scripts/ script.json")]
    end

    subgraph produce["Produce the episode"]
        producer["episode-producer Lambda<br/>TTS, feed, email"]
        audio[("S3 audio<br/>episodes/ MP3, feeds/, player/")]
    end

    subgraph publish["Listen"]
        cdn["CloudFront<br/>secret path token"]
        apps(["Podcast apps<br/>feed.xml"])
        player(["Mobile web player"])
        inboxmail(["Episode email"])
    end

    subgraph external["External services"]
        claude["Claude<br/>script rewrite"]
        meteo["Open-Meteo<br/>Denver weather, ski snow"]
        tts["Amazon Polly or<br/>OpenAI TTS"]
    end

    you --> ses --> raw -- "ObjectCreated" --> rawq --> builder
    builder <--> inbox
    builder -- "day still waiting" --> settleq
    settleq -- "quiet: build what arrived" --> builder
    builder -. "fetch" .-> meteo
    builder -. "rewrite, template fallback" .-> claude
    builder -- "all sources in, or settled" --> scripts
    scripts -- "ObjectCreated, async" --> producer
    producer -. "synthesize" .-> tts
    producer --> audio
    producer -- "SES send" --> inboxmail
    audio --> cdn
    cdn --> apps
    cdn --> player
```

How a morning works:

1. **Forward.** You forward the day's newsletters. SES stores each raw email in S3, and the S3
   event lands on the raw-email queue.
2. **Stage.** The briefing builder parses each forward, keeps configured sources, cleans out
   ads and footers, and stages the stories under the forwarder and local date.
3. **Wait or build.** Once every daily newsletter is staged, the builder writes the script right
   away. If one is missing, it schedules a settle check. When forwarding has been quiet for 3
   minutes, the day is built from whatever arrived. A weekly joins the next episode built within
   7 days.
4. **Write.** Claude turns the stories into a podcast-style script. It opens with Denver weather
   and a ski snow report from Open-Meteo. If Claude fails, the template script is used, and if
   the weather fetch fails, that segment is skipped.
5. **Produce.** The new script triggers the episode producer. It synthesizes the MP3, rewrites
   the podcast feed and the player's episode list, and emails you a link.
6. **Listen.** CloudFront serves the feed, MP3s, and web player from the private audio bucket.
   Every URL carries a secret token.

Reliability, briefly:

- **Idempotent.** Scripts and episodes are keyed by a fingerprint of the newsletter content.
  Redeliveries and re-forwards build nothing new, and a changed or late newsletter becomes an
  "(update N)" episode.
- **Dead-letter queues.** Each queue has one, and so do async episode-producer invocations.
  The CloudWatch dashboard shows all three.
- **Never blocked on a vendor.** Claude, Open-Meteo, and a missing newsletter each degrade the
  episode instead of stopping it.

## Repository Layout

```text
hearletter-fm/
├── config/
│   └── briefing.json       # Newsletter sources that make up the morning briefing
├── docs/                   # Pipeline design, bootstrap checklist, plans
├── infra/
│   └── terraform/          # AWS stack (SES, S3, SQS, Lambda, CloudFront, CloudWatch dashboard)
├── packages/
│   ├── domain/             # Briefing domain models and config types
│   └── utils/              # Text helpers
├── scripts/                # Packaging, local runner, raw email inspector
├── services/
│   ├── briefing-builder/   # Raw emails and settle checks -> one daily script
│   ├── episode-producer/   # Script -> MP3, feed, player list, email
│   └── shared/             # Parsing, cleaning, script writing, weather, TTS, storage, feed
├── tests/
└── web/
    └── player/             # Static mobile web player served by CloudFront
```

## Local Development

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
make test
```

Run the builder against raw MIME files on disk. Output uses the same key layout as S3, under
`artifacts/local/briefing/`:

```bash
make local-briefing                                            # the Morning Brew fixture
python3 scripts/run_local_briefing.py <dir-of-raw-emails>     # your own samples
OPENAI_API_KEY=sk-... python3 scripts/run_local_briefing.py <dir> --synthesize   # also make the MP3
```

## Inspecting A Raw SES Email

After SES stores a test email in S3, download the raw MIME file and inspect it without dumping large inline images:

```bash
aws s3 cp s3://<raw-email-bucket>/<object-key> tmp/test.eml
python3 scripts/inspect_raw_email.py tmp/test.eml
```

To print decoded text parts in full:

```bash
python3 scripts/inspect_raw_email.py tmp/test.eml --extract-text
```

To save decoded non-text parts such as inline images:

```bash
python3 scripts/inspect_raw_email.py tmp/test.eml --save-attachments-dir tmp/email-parts
```

## Listening On Your Phone

Each episode email links to a mobile web player, opened on that episode. It has large
play/skip controls, a speed setting from 1x to 2x, lock-screen and headphone controls, resume
where you left off, and played markers. It lists the last 7 days. Add it to your home screen to
open it like an app.

To go back to the plain MP3 link in the email, apply with `-var="episode_link=mp3"`. The player
stays deployed, so you can switch back to it at any time.

Preview the player locally before deploying, using sample episodes from `artifacts/voice-samples`:

```bash
make preview-player   # open the printed URL; on a phone, use your laptop's LAN IP
make test-web         # player logic and CloudFront function tests (Node 20+)
```

## Listening In A Podcast App

Episodes are published to a private podcast feed, served by CloudFront and gated by a secret
token in the URL. It lists the last 7 days, using the latest version of each day. Print your
subscribe and player URLs once after deploying:

```bash
make feed
```

Paste it into Apple Podcasts ("Follow a Show by URL") or Overcast ("Add URL"). New episodes
then appear automatically. Every episode email also includes the feed link, and its MP3 link
no longer expires. Treat the URL like a password. To rotate it, run
`terraform apply -replace=random_password.feed_token ...` and subscribe again.

## Generating Today's Episode On Demand

A day missing a newsletter builds on its own about 3 minutes after your last forward. To build
today's episode immediately from whatever has arrived, run:

```bash
make episode
```

The MP3 email follows. Running it again does nothing unless the newsletters changed.

## Managing Newsletter Sources

Edit [config/briefing.json](config/briefing.json), then package and apply. The SQS batch size is
derived from the number of sources. See [docs/briefing-pipeline.md](docs/briefing-pipeline.md) for
every field.

## Script Writing

Claude (`claude-opus-5-5` by default) rewrites each day's stories into a podcast-style script
when `anthropic_api_key_secret_arn` is set. Any failure falls back to the template script. See
[docs/briefing-pipeline.md](docs/briefing-pipeline.md#script-writing-with-claude).

## TTS Providers

`episode-producer` picks a provider with `TTS_PROVIDER` (Terraform variable `tts_provider`):

- `openai` (deployed default): `gpt-4o-mini-tts`, voice `marin` unless `openai_tts_voice` is set.
- `polly`: Amazon Polly long-form engine, built for long narration, with voice Danielle. The
  other long-form voices are Ruth, Gregory and Patrick. Set `polly_engine=generative` with
  `polly_voice_id=Joanna` for the cheaper previous voice. Polly is called in `polly_region`
  (default us-east-1), because us-east-2 offers neither long-form nor generative.

Long scripts are split at paragraph and sentence boundaries to fit each provider's request limit,
and the MP3 chunks are joined into one file.

The OpenAI key lives in Secrets Manager as the raw key or JSON like `{"api_key":"sk-..."}`.

## Observability

`terraform output dashboard_url` links to a CloudWatch dashboard covering S3, SQS (including
short-day settle checks), both Lambdas, SES sending, and the pipeline's structured log events.

Each dead-letter queue has a CloudWatch alarm that fires when it holds any message. Pass
`-var="alarm_email=you@example.com"` to get an email when one fires or clears. Confirm the SNS
subscription email once after the first apply.

To tail logs:

```bash
aws logs tail /aws/lambda/hearletter-fm-dev-briefing-builder --follow --region us-east-2
aws logs tail /aws/lambda/hearletter-fm-dev-episode-producer --follow --region us-east-2
```

Set `LOG_FULL_EVENTS=true` on a Lambda to log truncated full events while debugging.

## Deployment

```bash
make package-lambdas

cd infra/terraform
terraform apply \
  -var="aws_region=us-east-2" \
  -var="domain_name=beta.hearletter.fm" \
  -var="inbound_recipient=listen@beta.hearletter.fm" \
  -var="openai_api_key_secret_arn=arn:aws:secretsmanager:us-east-2:112894377436:secret:hearletter/openai-api-key-jxNQKi" \
  -var="anthropic_api_key_secret_arn=<anthropic-secret-arn>"
```

## Docs

- [Briefing Pipeline](docs/briefing-pipeline.md)
- [AWS Bootstrap Checklist](docs/aws-bootstrap.md)
- [Local Development](docs/local-development.md)
- [MVP Plan](docs/mvp-plan.md)
- [Milestones](docs/milestones.md)
