#pragma once

// HTTP routes for the settings page. They are registered on OTAServer's
// port-80 server *before* otaserver.run(), so "/" serves the page instead of
// the library's plain-text health check (/update, /config, /gif still work).

namespace web {

// Settings page and JSON API, used in both modes.
void registerRoutes();

// Setup hotspot: open AP "Kublet-xxxx", captive DNS answering every name with
// the AP address, and a redirect so phones pop up the setup page.
void startPortal();
void portalLoop();

}  // namespace web
