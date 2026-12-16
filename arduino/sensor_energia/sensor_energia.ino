// Gerado automaticamente pelo Painel Web Monitor Energia
#include <string.h>

const int PINO_SENSOR = 2;
const unsigned long DEBOUNCE_MS = 1500;
const unsigned long AMOSTRAGEM_MS = 25;
const unsigned long HEARTBEAT_MS = 30000;
const int ESTADO_ONLINE = HIGH;

int estadoEstavel = HIGH;
int ultimaLeitura = HIGH;
unsigned long ultimoTempoMudanca = 0;
unsigned long ultimoHeartbeat = 0;
unsigned long ultimaAmostragem = 0;

char cmdBuffer[24];
byte cmdIdx = 0;

void processarSerial() {
  while (Serial.available() > 0) {
    char c = (char)Serial.read();
    if (c == '\n' || c == '\r') {
      if (cmdIdx > 0) {
        cmdBuffer[cmdIdx] = '\0';
        if (strcmp(cmdBuffer, "PING") == 0) {
          Serial.println("PONG");
        } else if (strcmp(cmdBuffer, "STATUS?") == 0) {
          Serial.println(estadoEstavel == ESTADO_ONLINE ? "STATUS:ONLINE" : "STATUS:OFFLINE");
        }
        cmdIdx = 0;
      }
    } else if (cmdIdx < (sizeof(cmdBuffer) - 1)) {
      cmdBuffer[cmdIdx++] = c;
    } else {
      cmdIdx = 0;
    }
  }
}

void setup() {
  Serial.begin(9600);
  pinMode(PINO_SENSOR, INPUT_PULLUP);
  delay(2000);
  estadoEstavel = digitalRead(PINO_SENSOR);
  ultimaLeitura = estadoEstavel;
  unsigned long agora = millis();
  ultimoTempoMudanca = agora;
  ultimoHeartbeat = agora;
  ultimaAmostragem = agora;
  Serial.println(estadoEstavel == ESTADO_ONLINE ? "STATUS:ONLINE" : "STATUS:OFFLINE");
}

void loop() {
  processarSerial();

  unsigned long agora = millis();

  if ((agora - ultimaAmostragem) >= AMOSTRAGEM_MS) {
    ultimaAmostragem = agora;
    int leituraAtual = digitalRead(PINO_SENSOR);

    if (leituraAtual != ultimaLeitura) {
      ultimoTempoMudanca = agora;
      ultimaLeitura = leituraAtual;
    }

    if ((agora - ultimoTempoMudanca) >= DEBOUNCE_MS) {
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
  }

  if ((agora - ultimoHeartbeat) >= HEARTBEAT_MS) {
    ultimoHeartbeat = agora;
    Serial.println(estadoEstavel == ESTADO_ONLINE ? "HEARTBEAT:ONLINE" : "HEARTBEAT:OFFLINE");
  }
}
