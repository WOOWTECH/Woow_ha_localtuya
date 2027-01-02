# Install Integration

Install woowtech home from its own repository, `https://github.com/WOOWTECH/Woow_ha_localtuya`: as a custom repository in HACS, or with **Add from link** in the Marketplace of Home Assistant 2026.11 and later. The steps are in the README.

[:material-download: Install (Traditional Chinese)](https://github.com/WOOWTECH/Woow_ha_localtuya#安裝){ target=_blank .md-button }

!!! warning "Not the upstream package"
    Do not install `Local Tuya` or `xZetsubou/hass-localtuya` next to it. They use the same domain (`localtuya`), so only one of them can be installed.

<Br>

#### Add HUB
1. Adding hub options:

    a. Go to the [integration page](https://my.home-assistant.io/redirect/integrations/){target=_blank} in HA and click on `ADD INTEGRATION` in the bottom right corner, then choose `woowtech home`.

    b. Or use [MY: Add Integration](https://my.home-assistant.io/redirect/config_flow_start/?domain=localtuya){target=_blank}
<br><br>

2. The first form is [relay mode](relay_mode.md): it asks for four details of one gateway and needs no cloud project, Access ID or Secret. If woowtech home is already set up in this mode, this form does not appear: add gateways with `Add or update a gateway` in the options of the integration.

3. To use your own cloud project, or no cloud at all, leave the four gateway fields empty, open `Advanced settings`, tick `Use my own cloud project account instead (legacy)` and press `Submit`. This page follows (1)<br>
{ .annotate }

    1. ![](../images/init.png)
    
    a. If you prefer not to set up the cloud API, check `Disable Cloud API?`

    b. If you've set up a `cloud` account, you should have all the necessary information
    <br> [Get authentication data](../cloud_api.md#get-authorization-data).
