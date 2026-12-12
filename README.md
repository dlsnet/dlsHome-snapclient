# Esparagus Snapclient (dlsHome Fork)

> **This is a fork of [sonocotta/esparagus-snapclient](https://github.com/sonocotta/esparagus-snapclient).**
>
> The original project was created and is maintained by [Sonocotta](https://github.com/sonocotta). All credit for the original Esparagus Snapclient design, architecture, and implementation belongs to the original author and contributors. This fork builds on their excellent work and is released under the same [BSD 3-Clause License](LICENSE) as the upstream project.

## About the Original Project

[Esparagus Snapclient](https://github.com/sonocotta/esparagus-snapclient) is a synchronous multiroom audio streaming client for [Snapcast](https://github.com/CarlosDerSeher/snapclient) designed for ESP32-based audio devices, with particular focus on the [Sonocotta Esparagus](https://www.tindie.com/stores/sonocotta/) series of audio boards. The upstream project supports a wide range of hardware including the Esparagus HiFi, Loud, Amped, and Louder boards, Espressif LyraT development boards, and AI-Thinker boards. For the full list of supported hardware and the web installer, see the [upstream repository](https://github.com/sonocotta/esparagus-snapclient).

## Fork Purpose

This fork targets the **dlsHome** custom DAC board based on the `PCM5102A`, running on an `ESP32-S3` with `16 MB flash` and `PSRAM`. The SonosAmp board with three `TAS5805M` amplifiers is a future target.

The firmware was substantially reworked around the dlsHome DAC board, with the upstream board presets and installer removed. The revised playback path supports high-resolution 24-bit and 32-bit I²S output at sample rates up to 192 kHz, with improvements to buffering, clock synchronization, and recovery.

## Hardware

![ESP32 Air Streamer Lite v1.1, KiCad render](docs/images/air-streamer-lite-v1.1.jpg)

The dlsHome DAC board is published as the **ESP32 Air Streamer Lite**: an `ESP32-S3-WROOM-1-N16R8`, a `PCM5102A` DAC, USB-C power, and line out on a 3.5 mm jack, RCA jacks and a JST XH header. A `WIZ850io` Ethernet module is optional.

Order bare PCBs or assembled boards from the [PCBWay project page](https://www.pcbway.com/project/shareproject/ESP32_Air_Streamer_70d8ad75.html). It also has the BOM, connector and GPIO tables, and assembly notes. The picture is a KiCad render of v1.1. The boards running this firmware today are v1.0, and v1.1 replaces their discontinued 24 V buck module.

## Fork Scope

- Primary hardware target: custom `dlsHome` board with `PCM5102A`
- Primary MCU target: `ESP32-S3`
- Memory target: `16 MB flash` with `PSRAM`
- Supported network modes: `wifi` and `ethernet`
- Supported build entry point: [`build_pipeline.sh`](build_pipeline.sh)

This fork keeps a single codebase. The only intentional build-time switch between the two supported pipelines is the network transport:

- `wifi`
- `ethernet`

ESP32 does not use Wi-Fi and Ethernet at the same time in this project. The selected pipeline chooses the appropriate configuration overlay at build time.

## What Changed In This Fork

- Updated the project to compile and run well on `ESP32-S3` hardware with `PSRAM`
- Added a maintained build flow for both `wifi` and `ethernet`
- Added USB setup for Wi-Fi and device administration after flashing
- Added support for the `dlsHome` board's dedicated DAC/AMP power-switch GPIOs
- Added support for the `dlsHome` board's dedicated dual status LEDs
- Improved playback behavior and recovery for modern use on the maintained target
- Improved handling of higher audio sample rates on the maintained hardware path

## Support Status

Supported and maintained:

- `ESP-IDF v6.1.1`
- `ESP32-S3`
- `PCM5102A` custom board flow
- `wifi` pipeline
- `ethernet` pipeline

The `TAS5805M` driver remains for SonosAmp development. Its three-amplifier setup, DSP crossovers, and power sequencing are not implemented for that board yet. Do not flash the current firmware to SonosAmp or connect its speakers.

Build from source and flash over USB to try the firmware. The web installer is awaiting replacement firmware.

For DAC playback, the player serializes mute and 0% volume requests, but the `v 1.00 4L` PCB ties the PCM5102A XSMT pin high and leaves the configured GPIO40 mute pin unconnected. Immediate physical mute is therefore unverified and must not be relied on. A nonzero volume change applies when the player next prepares a PCM fragment; audio already prepared or accepted by I2S keeps its prior gain. During progressing playback, the delay is bounded by the configured Snapserver buffer and output queue/DMA drain; its actual duration still needs board measurement. At 100% volume, gain leaves sample values unchanged; lower volume intentionally scales them.

Not supported in this fork:

- Old board-specific build presets from upstream
- Older compile/flash instructions based on directly calling `idf.py build flash monitor` against the repo root config

## Repository Layout

- [`build_pipeline.sh`](build_pipeline.sh): supported build and flash entry point
- [`sdkconfig.defaults`](sdkconfig.defaults): tracked base project config
- [`sdkconfig.overlay.wifi`](sdkconfig.overlay.wifi): Wi-Fi pipeline overlay
- [`sdkconfig.overlay.ethernet`](sdkconfig.overlay.ethernet): Ethernet pipeline overlay

## Setup

Clone the repository and its submodules:

```bash
git clone --recursive https://github.com/dlsnet/dlsHome-snapclient.git
cd dlsHome-snapclient
```

If you already cloned without submodules:

```bash
git submodule update --init --recursive
```

Install ESP-IDF v6.1.1 alongside your existing SDK.

```bash
git clone --branch v6.1.1 --depth 1 --recurse-submodules https://github.com/espressif/esp-idf.git "$HOME/esp/esp-idf-v6.1.1"
"$HOME/esp/esp-idf-v6.1.1/install.sh" esp32s3
```

Typical local environment:

```bash
export IDF_PATH="$HOME/esp/esp-idf-v6.1.1"
source "$IDF_PATH/export.sh"
```

By default, `build_pipeline.sh` uses `$HOME/esp/esp-idf-v6.1.1` and an installed ESP-IDF 6.1 Python environment. Set `IDF_PATH` to use a different v6.1.1 checkout or `IDF_PYTHON_ENV_PATH` to select a particular Python environment.

## Snapserver address

Before building either transport, set `CONFIG_SNAPSERVER_HOST` in `sdkconfig.defaults` to your Snapserver's address or DNS name. The default stream port is 1704.

## Build and Flash

Use [`build_pipeline.sh`](build_pipeline.sh) for all supported builds.

If you run it without arguments, it will prompt for the pipeline:

```bash
./build_pipeline.sh
```

Build Wi-Fi firmware:

```bash
./build_pipeline.sh wifi build
```

Build Ethernet firmware:

```bash
./build_pipeline.sh ethernet build
```

Flash Wi-Fi firmware:

```bash
./build_pipeline.sh wifi -p /dev/cu.usbmodemXXXX flash
```

Flash Ethernet firmware:

```bash
./build_pipeline.sh ethernet -p /dev/cu.usbmodemXXXX flash
```

The script writes outputs to pipeline-specific build directories:

- `build-wifi/`
- `build-ethernet/`

Signed builds require committed firmware changes, initialized submodules, and a clean ESP-IDF checkout. Each transport uses detached copies of the firmware and SDK under its own `build-release-*` directory. Keep that directory intact until packaging finishes. Packaging checks the `release-inputs.json` recorded by both builds against the firmware commit, ESP-IDF commit, and dependency lock.

## First-boot setup

Keep the board connected to your computer through its USB Serial/JTAG port after flashing. Allow about 10 seconds for the first boot before connecting to the Wi-Fi setup. The device saves its Wi-Fi settings for subsequent boots.

1. For the Wi-Fi build, open [ESPHome Web](https://web.esphome.io/) in a Web Serial browser such as Chrome or Edge. Choose **Connect**, select the board's serial port, and choose **Connect to Wi-Fi** to enter your network name and password. For the Ethernet build, plug in the W5500 network connection.
2. Close ESPHome Web or disconnect it from the port. In your ESP-IDF Python environment, run the command below to create the device's administrator password. Use the same serial port you flashed.

```bash
python tools/commission_device.py /dev/cu.usbmodemXXXX
```

The setup tool prompts for your password and displays the device's HTTPS certificate fingerprint. To switch networks later, select **Change Wi-Fi** in ESPHome Web.

## Ethernet Notes

The Ethernet overlay selects the DAC board's W5500 transport. The [dlsHome board definition](components/audio_board/include/dlshome_board.h) assigns W5500 reset to GPIO45. SonosAmp uses GPIO17 for W5500 reset and needs its own board definition.

## Audio Notes

This fork currently builds the `PCM5102A` playback path on the `dlsHome` board. The `TAS5805M` source is retained for future SonosAmp support.

Choose the Snapserver buffer for the formats you use. The player accepts stereo at 44.1, 48, 88.2, 96, 176.4, and 192 kHz with 16-, 24-, or 32-bit PCM output when the buffer is above 40 ms and at most 2,000 ms. The buffer must hold one decoded chunk in addition to the 40 ms I²S DMA ring. Opus uses 16-bit output and its decoder's supported rates.

The 3,000 ms AirPlay deployment uses 48 kHz/24-bit stereo. Between 2,001 and 4,000 ms the player accepts only that format, and the nominal chunk length must cover the configured buffer within 256 queue entries. For example, a 3,000 ms buffer with 1,152-frame FLAC blocks fits. Switch Snapserver to 2,000 ms or less before using other formats. The board records `unsupported-stream` in its diagnostics and reports the rejected buffer in milliseconds.

The current SonosAmp schematic names an `ESP32-S3-WROOM-1U-N8R8` module (8 MB flash). The intended deployment module is believed to have 16 MB flash; confirm the assembled module before creating a SonosAmp firmware image.

## dlsHome Board Specifics

This fork contains `dlsHome`-specific support for discrete audio power control and separate idle/playback LEDs.

![Connector and GPIO map of the ESP32 Air Streamer Lite v1.1](docs/images/air-streamer-lite-v1.1-pinout.png)

Audio power-switch GPIOs used by this fork:

- `GPIO17`: DAC power / DAC analog enable
- `GPIO16`: amplifier power / AMP enable

Status LED GPIOs used by this fork:

- `GPIO2`: idle/status LED on the `dlsHome` board
- `GPIO5`: playback LED on the `dlsHome` board

On the `dlsHome` board these LEDs are used as:

- Solid red: device is powered on, has found the Snapserver, and is waiting for an audio feed
- Solid green: device is actively playing an audio feed
- Flashing red: device failed to find the Snapserver or has a connectivity issue

Snapserver connection failures keep the slow red flash while the client retries with bounded backoff. A decoder or player shutdown timeout can still reboot the board to avoid reusing live resources.

## Acknowledgments

This project is a fork of [sonocotta/esparagus-snapclient](https://github.com/sonocotta/esparagus-snapclient), created by [Sonocotta](https://github.com/sonocotta). The original project provides an excellent ESP32-based Snapcast client with broad hardware support and a web installer. We are grateful for their work in making multiroom audio accessible on ESP32 platforms.

The Snapcast ESP32 client itself is based on the work by [CarlosDerSeher/snapclient](https://github.com/CarlosDerSeher/snapclient).

## Links

- [ESP32 Air Streamer board](https://www.pcbway.com/project/shareproject/ESP32_Air_Streamer_70d8ad75.html) on PCBWay
- [Original Esparagus Snapclient](https://github.com/sonocotta/esparagus-snapclient) by Sonocotta
- [Snapcast ESP32 port](https://github.com/CarlosDerSeher/snapclient) by CarlosDerSeher
- [Sonocotta Hardware](https://www.tindie.com/stores/sonocotta/)
- [ESP-IDF Documentation](https://docs.espressif.com/projects/esp-idf/)

## License

This project is licensed under the **BSD 3-Clause License**, the same license as the [original upstream project](https://github.com/sonocotta/esparagus-snapclient).

See the [LICENSE](LICENSE) file for the full license text.

```
BSD 3-Clause License

Copyright (c) 2025, sonocotta
Copyright (c) 2025-2026, dlsnet (fork modifications)

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions are met:

1. Redistributions of source code must retain the above copyright notice, this
   list of conditions and the following disclaimer.

2. Redistributions in binary form must reproduce the above copyright notice,
   this list of conditions and the following disclaimer in the documentation
   and/or other materials provided with the distribution.

3. Neither the name of the copyright holder nor the names of its
   contributors may be used to endorse or promote products derived from
   this software without specific prior written permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
```
