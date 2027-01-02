# Report an issue

Report issues of woowtech home in [its own repository](https://github.com/WOOWTECH/Woow_ha_localtuya/issues){target=_blank}, not upstream.

Whenever you write a bug report, it's incredibly helpful to include debug logs directly. Otherwise, we'll need to request them separately, prolonging the process. Please enable debug logs as shown and include them in your issue.

!!! warning
    Issues are public. Debug logs and diagnostics contain device IDs, device names and the IP addresses of your home network. Read them first and replace these before you post, and never post a local key, a password or a cloud secret.


### Enable from the UI
Via UI (1)
`Reload integration after enabling the debug from the UI`
{.annotate}

1. ![](images/report_bug_enable_debug_ui.png)



### Enable from Configuration file 
Configuration.yaml file `Recommended` <br>
Add the below line into your `configuration.yaml` that located in HA config directory. <br>

!!! note 
    Editing the `configuration` file will require an HA restart to apply the changes.

```yaml
logger:
  default: warning
  logs:
    custom_components.localtuya: debug
    custom_components.localtuya.pytuya: debug
```

### Enable device debug.
Then, edit the device that is showing problems and check `Enable debug (must be manually enabled in configuration.yaml too)` (1)
{.annotate}

1. ![](images/report_bug_enable_device_debug.png)
