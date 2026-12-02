#include <assert.h>
#include <stdint.h>
#include <string.h>

#include <algorithm>
#include <string>
#include <vector>

#include "improvWifi.h"
#include "improv_credentials.h"

static wifi_config_t config{};
static int attempts = 0;
static int errors = 0;
static std::vector<uint8_t> output;
static std::vector<std::vector<uint8_t>> responses;
static bool connected = false;

static bool isConnected() { return connected; }

static bool connect(const char *ssid, size_t ssid_length, const char *password,
                    size_t password_length) {
  ++attempts;
  assert(improv_copy_credentials(&config, ssid, ssid_length, password,
                                 password_length));
  return false;  // Exercise the failed-onboarding response without a device.
}

static void write(const unsigned char *bytes, int length) {
  output.insert(output.end(), bytes, bytes + length);
  responses.emplace_back(bytes, bytes + length);
}

static void error(ImprovTypes::Error) { ++errors; }

static std::vector<uint8_t> frame(const std::vector<uint8_t> &rpc) {
  std::vector<uint8_t> out = {'I', 'M', 'P', 'R', 'O', 'V', 1, 3,
                              static_cast<uint8_t>(rpc.size())};
  out.insert(out.end(), rpc.begin(), rpc.end());
  uint8_t sum = 0;
  for (uint8_t byte : out) sum += byte;
  out.push_back(sum);
  return out;
}

static std::vector<uint8_t> settings(const std::string &ssid,
                                     const std::string &password) {
  std::vector<uint8_t> rpc = {ImprovTypes::WIFI_SETTINGS,
                              static_cast<uint8_t>(2 + ssid.size() + password.size()),
                              static_cast<uint8_t>(ssid.size())};
  rpc.insert(rpc.end(), ssid.begin(), ssid.end());
  rpc.push_back(static_cast<uint8_t>(password.size()));
  rpc.insert(rpc.end(), password.begin(), password.end());
  return frame(rpc);
}

static void send(ImprovWiFi &improv, const std::vector<uint8_t> &bytes,
                 size_t chunk = SIZE_MAX) {
  for (size_t i = 0; i < bytes.size();) {
    size_t count = std::min(chunk, bytes.size() - i);
    improv.handleSerial(bytes.data() + i, count);
    i += count;
  }
}

int main() {
  ImprovWiFi improv;
  improv.setDeviceInfo(ImprovTypes::CF_ESP32_S3, "snapclient", "test",
                       "snapclient");
  improv.serialWrite(write);
  improv.onImprovError(error);
  improv.setCustomConnectWiFi(connect);
  improv.setCustomisConnected(isConnected);

  send(improv, frame({ImprovTypes::GET_CURRENT_STATE, 0}));
  assert(responses.size() == 1);
  assert(responses[0] ==
         std::vector<uint8_t>({'I', 'M', 'P', 'R', 'O', 'V', 1,
                               ImprovTypes::TYPE_CURRENT_STATE, 1,
                               ImprovTypes::STATE_AUTHORIZED, 226}));
  responses.clear();
  output.clear();

  connected = true;
  send(improv, frame({ImprovTypes::GET_CURRENT_STATE, 0}));
  assert(responses.size() == 2);
  assert(responses[0] ==
         std::vector<uint8_t>({'I', 'M', 'P', 'R', 'O', 'V', 1,
                               ImprovTypes::TYPE_CURRENT_STATE, 1,
                               ImprovTypes::STATE_PROVISIONED, 228}));
  assert(responses[1].size() > 10 &&
         responses[1][7] == ImprovTypes::TYPE_RPC_RESPONSE &&
         responses[1][9] == ImprovTypes::GET_CURRENT_STATE);
  responses.clear();
  output.clear();

  // A complete 128-byte frame is accepted even when delivered byte by byte.
  std::vector<uint8_t> full(118, 'x');
  full[0] = ImprovTypes::GET_DEVICE_INFO;
  full[1] = 116;
  send(improv, frame(full), 1);
  assert(!output.empty());
  output.clear();

  // A declared 129-byte frame is rejected before its payload is appended.
  auto too_long = frame(std::vector<uint8_t>(119, 'x'));
  assert(frame(full).size() == 128 && too_long.size() == 129);
  send(improv, too_long);
  assert(errors == 1 && attempts == 0);

  std::string ssid(32, 'S');
  std::string secret(64, 'Q');
  auto valid = settings(ssid, secret);
  send(improv, valid, 7);
  assert(attempts == 1);
  assert(memcmp(config.sta.ssid, ssid.data(), 32) == 0);
  assert(memcmp(config.sta.password, secret.data(), 64) == 0);
  assert(std::search(output.begin(), output.end(), secret.begin(), secret.end()) ==
         output.end());
  output.clear();

  auto broken_checksum = valid;
  broken_checksum.back() ^= 1;
  send(improv, broken_checksum);
  assert(errors == 3 && attempts == 1);

  // UART loss clears an incomplete frame before the next request.
  improv.handleSerial(valid.data(), 12);
  improv.resetSerial();
  send(improv, frame({ImprovTypes::GET_CURRENT_STATE, 0}));
  assert(attempts == 1);

  auto malformed = frame({ImprovTypes::WIFI_SETTINGS, 1, 32});
  send(improv, malformed);
  assert(errors == 4 && attempts == 1);
  send(improv, frame({ImprovTypes::WIFI_SETTINGS, 2, 1, 'A'}));
  assert(errors == 5 && attempts == 1);
  send(improv, frame({ImprovTypes::WIFI_SETTINGS, 4, 1, 'A', 5, 'x'}));
  assert(errors == 6 && attempts == 1);
  send(improv, settings(std::string(33, 'S'), "pass"));
  send(improv, settings("ssid", std::string(65, 'P')));
  send(improv, settings(std::string("a\0b", 3), "pass"));
  assert(errors == 9 && attempts == 1);

  auto open = settings("open", "");
  auto coalesced = open;
  coalesced.insert(coalesced.end(), valid.begin(), valid.end());
  send(improv, coalesced);
  assert(attempts == 3);
  assert(memcmp(config.sta.ssid, ssid.data(), 32) == 0);
  assert(memcmp(config.sta.password, secret.data(), 64) == 0);

  wifi_config_t copy = config;
  assert(!improv_copy_credentials(&copy, std::string(33, 'S').data(), 33,
                                  "pass", 4));
  assert(memcmp(&copy, &config, sizeof(copy)) == 0);
  assert(!improv_copy_credentials(&copy, "ssid", 4,
                                  std::string(65, 'P').data(), 65));
  assert(memcmp(&copy, &config, sizeof(copy)) == 0);
  assert(improv_copy_credentials(&copy, "open", 4, "", 0));
  for (uint8_t byte : copy.sta.password) assert(byte == 0);
}
