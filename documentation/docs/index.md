# Overview

LocalTuya is an [HomeAssistant](https://www.home-assistant.io/){target="_blank"} integration that enables you to control your Tuya-based smart devices directly within your local network. 


!!! info "LocalTuya is a Hub "
    `LocalTuya` serves as a hub. After setup, whether using `cloud` or `no cloud`, you can manage your devices through the entry configuration UI in `hub configuration`.
    <!-- `Each Tuya account can be add on it's own` -->


!!! info "Cloud API"
    LocalTuya uses the cloud only to obtain device data and pre-fill the required fields for you.

    It offers many features to simplify device setup.

    `LocalTuya` can be used independently of the cloud.

[:material-file-document: Usage](usage/installation.md){.md-button}
[:material-download: Install (Traditional Chinese)](https://github.com/WOOWTECH/Woow_ha_localtuya#安裝){ target=_blank .md-button }


## Features
<!-- - Supported protocols: `3.1`, `3.2`, `3.3`, `3.4`, and `3.5` -->
- [Cloud API](cloud_api.md) `Optional - Only used to assist in the devices setup process`
- [Relay mode](usage/relay_mode.md) `woowtech home build - set up gateways without a cloud project, using a name tag (Traditional Chinese)`
- Supported Sub-devices: `Devices that function through gateways`
- Auto-configure devices - *`Requires relay mode or a cloud API setup`*
- Automatic insertion - *`Requires relay mode or a cloud API setup`*
- Devices discovery - *`Discovers Tuya devices on your network`* 

## Supported Platforms
- Alarm Control Panel
- Binary Sensor
- Button
- Climate
- Cover
- Fan
- Humidifier
- Light
- Lock
- Number
- Remote
- Select
- Sensor
- Siren
- Switch
- Vacuum
- Water Heater
