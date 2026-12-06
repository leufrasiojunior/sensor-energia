// Gerado automaticamente pelo Painel Web Monitor Energia
const int PINO_SENSOR = 2;
const unsigned long DEBOUNCE_MS = 1500;
const int ESTADO_ONLINE = HIGH;

int estadoEstavel = HIGH;
int ultimaLeitura = HIGH;
unsigned long ultimoTempoMudanca = 0;

void setup() {
  Serial.begin(9600);
  pinMode(PINO_SENSOR, INPUT_PULLUP);
  delay(2000);
  estadoEstavel = digitalRead(PINO_SENSOR);
  ultimaLeitura = estadoEstavel;
  Serial.println(estadoEstavel == ESTADO_ONLINE ? "STATUS:ONLINE" : "STATUS:OFFLINE");
}

void loop() {
  int leituraAtual = digitalRead(PINO_SENSOR);

  if (leituraAtual != ultimaLeitura) {
    ultimoTempoMudanca = millis();
    ultimaLeitura = leituraAtual;
  }

  if ((millis() - ultimoTempoMudanca) > DEBOUNCE_MS) {
    if (leituraAtual != estadoEstavel) {
      estadoEstavel = leituraAtual;
      if (estadoEstavel == ESTADO_ONLINE) {
        Serial.println("EVENTO:RETORNO");
      } else {
        Serial.println("EVENTO:QUEDA");
      }
    }
  }
}
