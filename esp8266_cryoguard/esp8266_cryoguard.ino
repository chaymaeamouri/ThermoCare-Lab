/*
 * ThermoCare Lab — Firmware HTTP ESP8266 / ESP32 + DHT11
 * Envoie les mesures vers POST /api/releves/ avec clé API (X-API-Key)
 * et adapte sa période d'envoi selon la réponse JSON du serveur.
 */

#if defined(ESP32)
  #include <WiFi.h>
  #include <HTTPClient.h>
#else
  #include <ESP8266WiFi.h>
  #include <ESP8266HTTPClient.h>
#endif

#include <WiFiClient.h>
#include <DHT.h>

/* ================= CONFIGURATION ================= */
const char* WIFI_SSID = "VOTRE_SSID_WIFI";
const char* WIFI_PASSWORD = "VOTRE_MOT_DE_PASSE_WIFI";

// URL complète du serveur Django (ex: http://172.20.10.2:8000/api/releves/ en local)
const char* SERVER_URL = "http://172.20.10.2:8000/api/releves/";
const char* SENSOR_API_KEY = "changez_cette_cle_api_capteur"; // doit correspondre à SENSOR_API_KEY dans .env
const char* DEVICE_UID = "esp8266-001";

#define DHTPIN D1      // NodeMCU D1 (GPIO5) — fallback auto sur D2 (GPIO4) si câblé sur D2
#define DHTPIN_ALT D2
#define DHTTYPE DHT11

const int MAX_RETRIES = 3;
const unsigned long RETRY_DELAY_MS = 5000;
unsigned long sendIntervalMs = 1200000UL; // 1200 s (20 min) par défaut, mis à jour par le serveur
/* ================================================= */

DHT dht(DHTPIN, DHTTYPE);
DHT dhtAlt(DHTPIN_ALT, DHTTYPE);
unsigned long lastSendAt = 0;
bool firstRun = true;

void connectWifi() {
  if (WiFi.status() == WL_CONNECTED) {
    return;
  }
  Serial.print("Connexion WiFi à ");
  Serial.println(WIFI_SSID);
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);

  int tries = 0;
  while (WiFi.status() != WL_CONNECTED && tries < 60) {
    delay(500);
    Serial.print(".");
    tries++;
  }
  Serial.println();
  if (WiFi.status() == WL_CONNECTED) {
    Serial.print("WiFi connecté, IP : ");
    Serial.println(WiFi.localIP());
  } else {
    Serial.println("Échec connexion WiFi.");
  }
}

unsigned long parsePeriodFromResponse(const String& body, unsigned long fallbackMs) {
  int idx = body.indexOf("\"periode\"");
  if (idx < 0) return fallbackMs;
  int colon = body.indexOf(':', idx);
  if (colon < 0) return fallbackMs;
  long sec = body.substring(colon + 1).toInt();
  if (sec >= 1 && sec <= 86400) {
    return (unsigned long)sec * 1000UL;
  }
  return fallbackMs;
}

bool sendMeasurementWithRetry(float temperature, float humidity) {
  char payload[160];
  snprintf(
    payload,
    sizeof(payload),
    "{\"temperature\":%.2f,\"humidity\":%.2f,\"device_uid\":\"%s\"}",
    temperature,
    humidity,
    DEVICE_UID
  );

  for (int attempt = 1; attempt <= MAX_RETRIES; attempt++) {
    connectWifi();
    if (WiFi.status() != WL_CONNECTED) {
      delay(RETRY_DELAY_MS);
      continue;
    }

    WiFiClient client;
    HTTPClient http;
    http.setTimeout(10000);
    if (!http.begin(client, SERVER_URL)) {
      Serial.println("Impossible d'initialiser HTTPClient.");
      delay(RETRY_DELAY_MS);
      continue;
    }

    http.addHeader("Content-Type", "application/json");
    http.addHeader("X-API-Key", SENSOR_API_KEY);

    int httpCode = http.POST((uint8_t*)payload, strlen(payload));
    String respBody = http.getString();
    http.end();

    Serial.printf("Tentative %d/%d -> HTTP %d | %s\n", attempt, MAX_RETRIES, httpCode, respBody.c_str());

    if (httpCode == 201 || httpCode == 200) {
      sendIntervalMs = parsePeriodFromResponse(respBody, sendIntervalMs);
      Serial.printf("Période active : %lu s\n", sendIntervalMs / 1000UL);
      return true;
    }

    if (attempt < MAX_RETRIES) {
      delay(RETRY_DELAY_MS);
    }
  }
  return false;
}

void setup() {
  Serial.begin(115200);
  delay(200);
  dht.begin();
  dhtAlt.begin();
  delay(2000);
  connectWifi();
}

void loop() {
  unsigned long now = millis();
  if (firstRun || (now - lastSendAt >= sendIntervalMs)) {
    float humidity = dht.readHumidity();
    float temperature = dht.readTemperature();

    if (isnan(temperature) || isnan(humidity)) {
      humidity = dhtAlt.readHumidity();
      temperature = dhtAlt.readTemperature();
      if (!isnan(temperature) && !isnan(humidity)) {
        Serial.println("Capteur DHT11 détecté sur D2 (GPIO4).");
      }
    }

    if (isnan(temperature) || isnan(humidity)) {
      Serial.println("Lecture DHT11 invalide (NaN) sur D1 et D2, nouvel essai dans 2 s...");
      delay(2000);
      return;
    }

    firstRun = false;
    lastSendAt = now;
    Serial.printf("Mesure DHT11 : T=%.1f C | H=%.1f %%\n", temperature, humidity);
    sendMeasurementWithRetry(temperature, humidity);
  }
  delay(200);
}
