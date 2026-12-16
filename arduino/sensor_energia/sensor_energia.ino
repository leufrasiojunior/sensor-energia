// Gerado automaticamente pelo Painel Web Monitor Energia
const int PINO_SENSOR = 2;
const unsigned long DEBOUNCE_MS = 1500;
const unsigned long HEARTBEAT_MS = 30000;
const int ESTADO_ONLINE = HIGH;

int estadoEstavel = HIGH;
int ultimaLeitura = HIGH;
unsigned long ultimoTempoMudanca = 0;
unsigned long ultimoHeartbeat = 0;

void setup() {
  Serial.begin(9600);
  pinMode(PINO_SENSOR, INPUT_PULLUP);
  delay(2000);
  estadoEstavel = digitalRead(PINO_SENSOR);
  ultimaLeitura = estadoEstavel;
  ultimoHeartbeat = millis();
  Serial.println(estadoEstavel == ESTADO_ONLINE ? "STATUS:ONLINE" : "STATUS:OFFLINE");
}

void loop() {
  unsigned long agora = millis();
  int leituraAtual = digitalRead(PINO_SENSOR);

  if (leituraAtual != ultimaLeitura) {
    ultimoTempoMudanca = agora;
    ultimaLeitura = leituraAtual;
  }

  if ((agora - ultimoTempoMudanca) > DEBOUNCE_MS) {
    if (leituraAtual != estadoEstavel) {
      estadoEstavel = leituraAtual;
      ultimoHeartbeat = agora;
      if (estadoEstavel == ESTADO_ONLINE) {
        Serial.println("EVENTO:RETORNO");
      } else {
        Serial.println("EVENTO:QUEDA");
      }
    }
  }

  if ((agora - ultimoHeartbeat) >= HEARTBEAT_MS) {
    ultimoHeartbeat = agora;
    Serial.println(estadoEstavel == ESTADO_ONLINE ? "HEARTBEAT:ONLINE" : "HEARTBEAT:OFFLINE");
  }
}
