.PHONY: up down logs status restart-app build

NGROK_LOG := /tmp/voiceops/ngrok.log
NGROK_PID := /tmp/voiceops/ngrok.pid

up: ## Bring up app + db (Docker), start single static ngrok tunnel, PATCH Twilio
	@mkdir -p /tmp/voiceops
	@test -f .env || { echo ".env is missing — copy your secrets in first"; exit 1; }
	@python3 -c "import pyngrok" 2>/dev/null || { echo "host is missing pyngrok — run: pip install pyngrok"; exit 1; }
	docker compose up -d --build
	@echo "Waiting for app on :8000..."
	@for i in $$(seq 1 30); do \
	  curl -sf http://127.0.0.1:8000/ >/dev/null && break || sleep 1; \
	done
	@if [ -f $(NGROK_PID) ] && kill -0 $$(cat $(NGROK_PID)) 2>/dev/null; then \
	  echo "ngrok already running (pid $$(cat $(NGROK_PID)))"; \
	else \
	  echo "Starting ngrok tunnel (single static reserved domain)..."; \
	  nohup python3 scripts/ngrok_tunnels.py >> $(NGROK_LOG) 2>&1 < /dev/null & \
	  echo $$! > $(NGROK_PID); \
	  for i in $$(seq 1 30); do \
	    curl -sf http://127.0.0.1:4040/api/tunnels >/dev/null && break || sleep 1; \
	  done; \
	fi
	@set -a; . ./.env; set +a; \
	  curl -fsS -u "$$TWILIO_ACCOUNT_SID:$$TWILIO_AUTH_TOKEN" \
	    -d "VoiceUrl=$$PUBLIC_BASE_URL/twilio/voice" \
	    -d "VoiceMethod=POST" \
	    "https://api.twilio.com/2010-04-01/Accounts/$$TWILIO_ACCOUNT_SID/IncomingPhoneNumbers/$$TWILIO_PHONE_NUMBER_SID.json" \
	    >/dev/null \
	  && echo "Twilio VoiceUrl -> $$PUBLIC_BASE_URL/twilio/voice"
	@echo ""
	@echo "App local:  http://localhost:8000"
	@echo "ngrok UI:   http://localhost:4040"
	@grep -E '^(PUBLIC_BASE_URL|EMAIL_UPLOAD_BASE_URL)=' .env || true

down: ## Stop containers + host ngrok
	-@if [ -f $(NGROK_PID) ]; then kill $$(cat $(NGROK_PID)) 2>/dev/null || true; rm -f $(NGROK_PID); fi
	-@pkill -f "scripts/ngrok_tunnels.py" 2>/dev/null || true
	-@pkill -f "ngrok http 8000" 2>/dev/null || true
	docker compose down

logs: ## Tail app logs
	docker compose logs -f app

status: ## Show service + tunnel status
	@docker compose ps
	@echo "---"
	@curl -sf http://127.0.0.1:8000/ >/dev/null && echo "app local  ok" || echo "app local  down"
	@URL=$$(grep '^PUBLIC_BASE_URL=' .env | cut -d= -f2-); \
	  if [ -n "$$URL" ]; then \
	    curl -sf -H 'ngrok-skip-browser-warning: true' $$URL/ >/dev/null && echo "app public ok  $$URL" || echo "app public down $$URL"; \
	  fi

restart-app: ## Rebuild + restart just the app container
	docker compose up -d --build app

build: ## Build the app image without starting anything
	docker compose build
