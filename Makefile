.PHONY: setup up down restart logs ps superuser test test-stt update-attendee sync-now shell stt-keys stt-convert stt-logs sabah-reader-sql backend-env

setup:            ## first install / re-run safely
	./scripts/bootstrap.sh

up:
	docker compose up -d

stt-keys:         ## after adding/changing GLADIA_API_KEY (etc.) in .env — stores it in Attendee
	./scripts/bootstrap.sh --keys-only

stt-convert:      ## a Whisper fine-tune from Hugging Face → CTranslate2 in the stt volume: make stt-convert MODEL=org/name
	@test -n "$(MODEL)" || (echo "usage: make stt-convert MODEL=LocalDoc/azerbaijani-whisper-turbo"; exit 1)
	docker compose run --rm --no-deps --entrypoint sh stt /srv/convert-model.sh "$(MODEL)"

stt-logs:
	docker compose logs -f --tail=200 stt attendee-worker-transcription

sabah-reader-sql: ## SQL for the read-only role on the SABAH.OS database (password from .env)
	@./scripts/sabah-reader-sql.sh

backend-env:      ## the MEETBOT_API_URL / MEETBOT_API_TOKEN lines for each SABAH.OS backend .env
	@./scripts/backend-env.sh

down:
	docker compose down

# Restarts only the bridge — never the bot workers, so meetings in progress are not cut.
restart:
	docker compose up -d --build meetbot-web meetbot-worker

logs:
	docker compose logs -f --tail=200 meetbot-worker meetbot-web attendee-worker-bot stt

ps:
	docker compose ps

superuser:        ## login for the Meetbot admin (/admin/)
	docker compose exec meetbot-web python manage.py createsuperuser

sync-now:         ## run calendar sync + summaries once, right now
	docker compose exec meetbot-worker python manage.py run_worker --once

shell:
	docker compose exec meetbot-web python manage.py shell

test:             ## bridge unit tests (sqlite, no external services)
	docker compose run --rm --no-deps -e MEETBOT_DEBUG=1 -e MEETBOT_TESTING=1 -e DATABASE_URL=sqlite:// \
		meetbot-web python manage.py test meetings

test-stt:         ## stt unit tests (fake models, no download)
	docker compose run --rm --no-deps --entrypoint sh -v ./stt/tests:/srv/tests:ro stt -c "pip install --user -q httpx && python -m unittest discover -s tests"

update-attendee:  ## after bumping ATTENDEE_REF in .env; restarts bot workers — do it outside meeting hours
	./scripts/fetch-attendee.sh
	docker compose build attendee-app
	docker compose up -d
