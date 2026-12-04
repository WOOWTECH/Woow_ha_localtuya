"""Keep this integration's native brand images out of proxy/browser caches."""

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.start import async_at_started

from .const import DOMAIN


@callback
def async_setup_branding(hass: HomeAssistant) -> None:
    """Register after frontend/brands startup, including late integration setup."""

    @callback
    def register(_hass: HomeAssistant) -> None:
        if "brands" not in hass.config.components:
            # Older HA versions have no native custom-integration brand API.
            return

        from homeassistant.components.brands import BrandsIntegrationView

        hass.http.register_view(_brand_view_type(BrandsIntegrationView)(hass))

    async_at_started(hass, register)


def _brand_view_type(base_view):
    """Narrow the native route while retaining its authentication and fallbacks."""

    class WoowtechBrandView(base_view):
        # The more specific resource wins over the native {domain} route.
        url = f"/api/brands/integration/{DOMAIN}/{{image}}"
        name = "api:brands:woowtech_home"

        async def get(self, request, image):
            response = await super().get(request, DOMAIN, image)
            # Without explicit headers, Cloudflare applies its PNG cache TTL
            # even to token-gated images. An old icon can outlive a deployment
            # and the brand token that originally authorized its response.
            response.headers["Cache-Control"] = "private, no-store, max-age=0"
            response.headers["CDN-Cache-Control"] = "no-store"
            return response

    return WoowtechBrandView
