# AGENTS.md — Ground Station Rocket Telemetry

Guia para agentes que trabalham neste repositório. Leia antes de alterar código.

## Objetivo do projeto

Estação terrestre **offline** para telemetria de foguete experimental:

- Backend Flask + Flask-SocketIO em `http://127.0.0.1:5000` via `python app.py`.
- Aquisição por serial (ESP32, JSON por linha, 115200 baud) ou simulador físico coerente.
- Dashboard escuro com KPIs, gráficos Chart.js, orientação 3D Three.js e painel de comunicação.
- CSV persistente por sessão, exportação e validação rigorosa de pacotes.

## Comandos essenciais

```powershell
# Ambiente
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt

# Executar
python app.py

# Testes
.\.venv\Scripts\python.exe -m pytest -q

# Sintaxe Python
.\.venv\Scripts\python.exe -m compileall -q app.py config.py telemetry

# Sintaxe JavaScript (scripts clássicos)
node --check static/js/charts.js
node --check static/js/dashboard.js
```

Não há build frontend, bundler, npm em tempo de execução, CDN ou dependência de internet. As bibliotecas do navegador são arquivos locais versionados em `static/vendor/`.

## Mapa de arquivos

| Arquivo | Responsabilidade |
| --- | --- |
| `app.py` | app factory, rotas REST, handlers Socket.IO, logging, `main()` |
| `config.py` | `Settings`, variáveis `ROCKET_*`, diretórios, configuração pública |
| `telemetry/parser.py` | validação do protocolo, `Quaternion`, unidades, `TelemetryPacket` |
| `telemetry/state.py` | estado thread-safe, `SequenceTracker`, histórico, estatísticas |
| `telemetry/simulator.py` | voo 1-D, calibração de empuxo, atitude, pacotes simulados |
| `telemetry/serial_reader.py` | leitura em thread, buffer de linhas, reconexão |
| `telemetry/recorder.py` | CSV principal e CSV de rejeitados |
| `telemetry/processor.py` | ciclo de sessão, aquisição, ingestão, emissão |
| `templates/index.html` | estrutura e IDs usados pelo JS |
| `static/js/charts.js` | Chart.js, janela, unidades, limite de pontos |
| `static/js/dashboard.js` | Socket.IO, controles, estado da UI, render a 10 Hz |
| `static/js/orientation.js` | Three.js e conversão NED → Three |
| `static/css/style.css` | tema e responsividade |
| `tests/` | suíte pytest |

## Invariantes que não devem ser quebradas

1. **Offline de verdade.** Nunca adicione `<script src="https://...">`, imports remotos, fontes externas ou `@import url(...)`. Novas dependências de navegador devem ser versionadas em `static/vendor/` com licença.
2. **Uma aquisição por sessão.** Não crie threads de aquisição por cliente Socket.IO. O `TelemetryProcessor` é o único dono da sessão.
3. **Renderização desacoplada.** Pausar no navegador não pode parar aquisição nem gravação. O backend emite cada pacote aceito; a UI desenha a 10 Hz.
4. **Nenhum dado persistente descartado em silêncio.** Pacotes válidos — inclusive duplicados e fora de ordem — vão para o CSV. Linhas inválidas vão para `*_rejected.csv` com motivo.
5. **Simulação é identificável.** Pacotes simulados têm `simulated=True`, `source="simulation"` e banner na UI. Nunca misture valores simulados com medições reais.
6. **Não invente sensores.** Campos opcionais ausentes viram `None`/“n/d” e `validation_status="partial"`. Não preencha RSSI, SNR, quatérnion ou altitude fundida com valores fictícios.
7. **Temperatura é do BMP280.** A UI deve deixar claro que não é necessariamente a temperatura ambiente.
8. **Aceleração é força específica.** Está em g (ou m/s² após conversão) no referencial do corpo, incluindo a reação da gravidade.
9. **Convenção de atitude.** Quatérnion `(w,x,y,z)` = rotação ativa corpo FRD → NED. Euler Z-Y-X intrínseco. O modelo Three usa `(E, -D, -N)` e a matriz `M · R_ned · Mᵀ`.
10. **Sequência.** Duplicados/fora de ordem não atualizam `latest` nem o histórico, mas são registrados. Salto regressivo ≥ 1000 é reset de firmware.
11. **CSV síncrono.** Não introduza fila com descarte. Mantenha flush periódico e `fsync` no fechamento.

## Estilo

- Python 3.10+, type hints, `from __future__ import annotations`, dataclasses quando fizer sentido.
- Código e comentários em português; nomes de API/eventos em inglês.
- Threads com `daemon=True`, locks claros e exceções convertidas em eventos, nunca em morte silenciosa.
- Frontend em JavaScript ES2020, sem framework, com `"use strict"` nos scripts clássicos.
- Preserve os IDs de elementos usados por `dashboard.js` ao alterar `index.html`.

## Testes

- Execute a suíte inteira antes de concluir mudanças.
- Testes usam portas seriais falsas; não exigem ESP32 nem acesso à internet.
- Ao mudar o protocolo, atualize `parser.py`, os testes, o README e a UI.
- Ao mudar o simulador, valide coerência: apogeu próximo do alvo, pressão/temperatura dentro das faixas do parser, quatérnion unitário, giroscópio finito e taxa angular plausível.
- Evite testes dependentes de tempo real longos; use fábricas de simulador/serial injetáveis.

## Configuração e execução

- `Settings.from_env()` lê `ROCKET_*`; não leia `os.environ` diretamente em outros módulos.
- `create_app(settings, testing=True)` retorna `(app, socketio, processor)`. Sempre encerre o processor em testes (`processor.shutdown()`).
- Dados de runtime ficam em `data/` e `logs/`; ambos são ignorados pelo git.
- Não execute `git reset`, `git clean` ou remova arquivos não rastreados sem confirmação; o diretório pai pode conter trabalho do usuário.

## Limitações conhecidas

- Sem validação em hardware ESP32 real (apenas porta falsa nos testes).
- Yaw deriva sem magnetômetro.
- O simulador é 1-D vertical e limitado a apogeu de 15 km para permanecer dentro das faixas de pressão/temperatura aceitas.
- `altitude_fused_m` é opcional e fornecida pelo firmware; não existe Kalman real no servidor.
