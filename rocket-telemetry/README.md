# Ground Station — Telemetria de Foguete Experimental

Estação terrestre offline para aquisição, validação, visualização e registro de telemetria de um foguete experimental. O backend Flask + Flask-SocketIO recebe pacotes JSON de um ESP32 pela porta serial ou gera um voo fisicamente coerente em modo simulação. O dashboard escuro exibe KPIs, gráficos em tempo real, orientação 3D e o estado do enlace.

> **Aviso:** no modo SIMULAÇÃO todos os valores são gerados artificialmente e identificados como tal no dashboard, nos eventos e na coluna `simulated` do CSV. Nenhum valor simulado deve ser interpretado como medição real.

## Requisitos

- Windows, Linux ou macOS com Python 3.10 ou superior (testado com Python 3.11.4).
- Navegador moderno com WebGL (para o foguete 3D). O restante do dashboard funciona sem WebGL.
- ESP32 opcional. A aplicação inicia normalmente sem hardware conectado.
- **Sem internet em tempo de execução.** Socket.IO, Chart.js e Three.js são servidos localmente a partir de `static/vendor/`.

Dependências fixadas em `requirements.txt`:

| Pacote | Versão |
| --- | --- |
| Flask | 3.0.3 |
| Flask-SocketIO | 5.3.6 |
| python-socketio | 5.11.2 |
| python-engineio | 4.9.1 |
| simple-websocket | 1.0.0 |
| pyserial | 3.5 |
| pytest (desenvolvimento) | 8.2.2 |

Bibliotecas do navegador: socket.io-client 4.7.5, Chart.js 4.4.3 e Three.js 0.166.1, com licenças em `static/vendor/licenses/`.

## Instalação

```powershell
cd C:\Users\victh\Documents\rocket-telemetry
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

Para desenvolvimento e testes:

```powershell
python -m pip install -r requirements-dev.txt
```

## Execução

```powershell
python app.py
```

Abra <http://127.0.0.1:5000>. O servidor escuta apenas em `127.0.0.1` por padrão. Variáveis de ambiente com prefixo `ROCKET_` podem alterar a configuração (veja a tabela abaixo).

### Modos de aquisição

- **SIMULAÇÃO:** cria uma sessão de voo completa sem hardware. A dinâmica é vertical 1-D com arrasto quadrático; o empuxo é calibrado por bisseção para o apogeu alvo. A atitude vem de ângulos de Euler convertidos para quatérnion; o giroscópio é derivado numericamente do quatérnion e o acelerômetro mede força específica (inclui a reação da gravidade). Há fases `PAD`, `POWERED`, `COAST`, `DESCENT` e `LANDED`.
- **REAL:** abre a porta serial selecionada em 115200 baud (configurável), lê linhas JSON delimitadas por `\n` e tenta reconectar com backoff exponencial se a porta falhar. Uma sessão de aquisição é única, independentemente do número de navegadores abertos.

Controles do dashboard: iniciar/encerrar sessão, reiniciar simulação, pausar **somente a visualização** (aquisição e CSV continuam), limpar gráficos (não apaga o CSV), alternar unidade de aceleração (g ↔ m/s²), escolher janela dos gráficos e exportar o CSV.

## Protocolo serial

Uma mensagem JSON por linha, UTF-8, terminada em `\n`. Linhas malformadas, grandes demais ou inválidas nunca derrubam o servidor: são contabilizadas e gravadas em `*_rejected.csv`.

Exemplo de pacote completo:

```json
{
  "packet_id": 42,
  "timestamp_ms": 123456,
  "pressure_hpa": 1008.31,
  "temperature_c": 21.4,
  "altitude_baro_m": 41.2,
  "altitude_fused_m": 42.0,
  "accel_x_g": 1.02,
  "accel_y_g": -0.01,
  "accel_z_g": 0.03,
  "gyro_x_dps": 0.4,
  "gyro_y_dps": -0.2,
  "gyro_z_dps": 0.1,
  "quaternion": {"w": 0.7071, "x": 0.0, "y": 0.7071, "z": 0.0},
  "rssi_dbm": -68.0,
  "snr_db": 8.5
}
```

### Campos

| Campo | Obrigatório | Unidade / faixa de sanidade |
| --- | --- | --- |
| `packet_id` | sim | inteiro ≥ 0, monotônico por sessão |
| `timestamp_ms` | sim | inteiro ≥ 0, relógio do dispositivo |
| `pressure_hpa` | sim | hPa, 100–1200 |
| `temperature_c` | sim | °C, -80–150 (temperatura interna do BMP280, não necessariamente ambiente) |
| `accel_x_g`, `accel_y_g`, `accel_z_g` | sim | g, -100–100; força específica no referencial do corpo |
| `gyro_x_dps`, `gyro_y_dps`, `gyro_z_dps` | sim | °/s, -5000–5000 |
| `altitude_baro_m` | não | m, -1000–100000 |
| `altitude_fused_m` | não | m, -1000–100000 |
| `quaternion` | não | objeto `{w,x,y,z}` finito, norma > 0; normalizado pelo servidor |
| `rssi_dbm` | não | dBm, -200–0 |
| `snr_db` | não | dB, -50–100 |

Campos opcionais ausentes deixam o pacote com `validation_status="partial"` e são listados em `missing_fields`; a UI mostra “n/d” em vez de inventar valores.

### Convenções de atitude e unidades

- Referencial inercial **NED** (Norte-Leste-Baixo), destro.
- Referencial do corpo **FRD** (Frente-Direita-Baixo), destro.
- Quatérnion `(w, x, y, z)` = rotação ativa do corpo para NED: `v_ned = R(q) · v_body`.
- Roll/pitch/yaw em graus na convenção aeronáutica intrínseca **Z-Y-X** (yaw em Z, pitch em Y, roll em X).
- Acelerômetro em **g** de força específica (não aceleração inercial); a UI também permite exibir em **m/s²** multiplicando por 9,80665.
- Giroscópio em **°/s**.
- O MPU6050 não possui magnetômetro: o yaw recebido pode derivar e não é corrigido pelo backend.

### Sequência, duplicatas, reordenação e perdas

- `packet_id` duplicado é registrado no CSV com `validation_status="duplicate"`, mas não substitui o valor atual.
- Pacotes fora de ordem são registrados com `validation_status="out_of_order"` e não entram no histórico dos gráficos.
- Lacunas entre IDs aceitos incrementam `packets_lost_estimate` e geram o evento `packet_loss`.
- Um salto regressivo grande (≥ 1000 IDs) é interpretado como reinício do firmware (`sequence_reset`), não como perda eterna.

## Registro e exportação

Cada sessão cria dois arquivos em `data/`:

- `<session_id>.csv` — um registro por pacote sintaticamente válido, inclusive duplicados e fora de ordem.
- `<session_id>_rejected.csv` — linhas brutas rejeitadas, com motivo e origem, para diagnóstico.

O CSV principal contém: `session_id`, `mode`, `source`, `packet_id`, `timestamp_ms`, `received_at`, `received_at_ms`, `elapsed_s`, `validation_status`, `missing_fields`, `warnings`, pressão, temperatura, altitudes baro/fundida/relativa, aceleração XYZ e magnitude, giroscópio XYZ, quatérnion, Euler, RSSI, SNR, fase de voo e `simulated`. A gravação é síncrona em relação à aquisição (sem fila descartável), com flush periódico e `fsync` ao encerrar.

`GET /api/export` baixa o CSV da sessão ativa (ou o mais recente). `GET /api/export?session_id=<nome>.csv` baixa um arquivo específico; nomes passam por validação contra path traversal e arquivos `_rejected.csv`.

## API e eventos

### REST

| Rota | Descrição |
| --- | --- |
| `GET /` | Dashboard |
| `GET /api/health` | Estado do servidor e versão |
| `GET /api/config` | Configuração pública e portas detectadas |
| `GET /api/status` | Snapshot sem o histórico (útil para diagnóstico) |
| `GET /api/serial/ports` | Portas seriais disponíveis |
| `GET /api/sessions` | Arquivos CSV de sessão |
| `GET /api/export` | Download do CSV |

### Socket.IO

| Evento | Direção | Conteúdo |
| --- | --- | --- |
| `telemetry_snapshot` | servidor → cliente | sessão, estatísticas, último pacote, histórico e conexões |
| `telemetry_update` | servidor → cliente | pacote aceito + estatísticas + sessão/modo |
| `connection_status` | servidor → cliente | estado de `serial` ou `simulator` |
| `session_status` | servidor → cliente | início/fim, motivo, duração e informações do CSV |
| `telemetry_error` | servidor → cliente | código, mensagem, severidade e contadores suprimidos |
| `request_snapshot` | cliente → servidor | solicita novo snapshot |
| `start_session` | cliente → servidor | `{mode, options}` |
| `stop_session` | cliente → servidor | encerra a sessão |
| `restart_simulation` | cliente → servidor | reinicia a simulação com novos parâmetros |

O dashboard renderiza a 10 Hz, mas o backend emite cada pacote aceito. Buffers de gráfico são limitados no navegador; o CSV não sofre esse limite.

## Configuração

Variáveis de ambiente (prefixo `ROCKET_`):

| Variável | Padrão | Uso |
| --- | --- | --- |
| `ROCKET_HOST` | `127.0.0.1` | endereço de escuta |
| `ROCKET_PORT` | `5000` | porta HTTP/Socket.IO |
| `ROCKET_DATA_DIR` | `./data` | CSVs de sessão |
| `ROCKET_LOG_DIR` | `./logs` | log rotativo |
| `ROCKET_SERIAL_PORT` | `COM3` | porta serial sugerida |
| `ROCKET_SERIAL_BAUD` | `115200` | baudrate padrão |
| `ROCKET_SIM_RATE_HZ` | `20` | taxa de geração do simulador |
| `ROCKET_SIM_DURATION_S` | `180` | duração máxima da simulação |
| `ROCKET_SIM_APOGEE_M` | `1000` | apogeu alvo (10–15000 m) |
| `ROCKET_SIM_NOISE` | `1.0` | escala de ruído (0–5) |
| `ROCKET_SIM_LOSS_PROBABILITY` | `0.0` | perda simulada de pacotes (0–1) |
| `ROCKET_SIM_SEED` | aleatória | semente determinística |
| `ROCKET_HISTORY_SIZE` | `5000` | pontos mantidos no backend |
| `ROCKET_SNAPSHOT_POINTS` | `1500` | pontos enviados no snapshot |
| `ROCKET_STALE_AFTER_S` | `3.0` | limiar do aviso de dados desatualizados |
| `ROCKET_LAUNCH_REFERENCE_ALTITUDE_M` | automático | referência fixa de altitude relativa |

## Arquitetura

```text
app.py                     Flask, rotas REST, eventos Socket.IO e entrada
config.py                  configuração e diretórios
telemetry/parser.py        protocolo, validação, quatérnion e unidades
telemetry/state.py         estado thread-safe, sequência, perdas e histórico
telemetry/simulator.py     dinâmica de voo e geração de pacotes simulados
telemetry/serial_reader.py leitura serial, buffer e reconexão
telemetry/recorder.py      CSV por sessão e arquivo de rejeitados
telemetry/processor.py     orquestração de sessão, aquisição e emissão
templates/index.html       estrutura do dashboard
static/js/charts.js        gráficos Chart.js
static/js/dashboard.js     Socket.IO, controles e renderização a 10 Hz
static/js/orientation.js   foguete Three.js e conversão NED → Three
static/css/style.css       tema escuro responsivo
static/vendor/             bibliotecas locais + licenças
tests/                     suíte pytest
```

A aquisição roda em uma thread por sessão (simulador ou leitor serial). O estado é protegido por `RLock`; o Socket.IO apenas serializa cópias. O navegador pode recarregar ou abrir várias abas sem duplicar a aquisição.

## Testes

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

A suíte cobre: validação de campos/faixas/JSON, quatérnions e Euler, unidades, sequência/perdas/reinício, estado e histórico, simulador (fases, apogeu, pressão/temperatura, força específica, giroscópio, perda de pacotes), gravação CSV e rejeitados, exportação e segurança de caminho, leitor serial com porta falsa/reconexão, ciclo de vida do processador, Socket.IO, configuração e ausência de recursos remotos/CDN.

## Limitações e avisos

- Não foi validado com um ESP32 físico nesta máquina; o modo REAL foi exercitado com porta serial falsa nos testes.
- A temperatura é a leitura interna do BMP280; pode diferir da temperatura ambiente.
- O acelerômetro reporta força específica; em repouso na plataforma o eixo do nariz mede aproximadamente +1 g.
- Não há filtro de Kalman real: `altitude_fused_m` é um campo opcional fornecido pelo firmware; o simulador gera uma estimativa sintética marcada como simulada.
- Sem magnetômetro, o yaw pode derivar.
- O simulador é 1-D vertical e não modela vento, rotação do veículo em 3D, separação de estágios ou dinâmica de paraquedas além do arrasto quadrático.
- WebGL pode estar indisponível em máquinas virtuais; nesse caso a orientação numérica continua funcionando.

## Solução de problemas

- **Porta 5000 ocupada:** defina `ROCKET_PORT` ou encerre o processo que usa a porta.
- **Nenhuma porta serial listada:** instale o driver USB-serial do ESP32, confirme o cabo e use “Atualizar portas”.
- **Serial reconectando:** verifique se outro programa (monitor serial) não está usando a porta e se o baudrate coincide.
- **Gráficos não aparecem:** confirme que `static/vendor/chart.umd.min.js` existe e que o navegador não bloqueou scripts locais.
- **Foguete 3D ausente:** verifique suporte a WebGL; os valores de roll/pitch/yaw continuam disponíveis.
- **Dependências:** se `python app.py` falhar por import, ative o `.venv` e reinstale `requirements.txt`.

## Licenças de terceiros

Chart.js (MIT), socket.io-client (MIT) e Three.js (MIT) são distribuídos localmente. Os textos completos estão em `static/vendor/licenses/`.
