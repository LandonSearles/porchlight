# Porchlight

A self-hosted home dashboard with live cameras, app shortcuts, Minecraft server status and server stats on one page. It works on a computer and as a Home Screen app on a phone.

![Porchlight showing outdoor and indoor cameras, app shortcuts, Minecraft servers and server stats](docs/screenshot.png)

*The screenshot uses test patterns in place of real cameras.*

I designed this for my own home server and built it with Claude, Anthropic's AI assistant.

## What it does

- **Local cameras** play live, with a full-size HD view. Tapo, Reolink, Amcrest, Dahua and Hikvision are built in, and any other camera with an H.264 or H.265 RTSP stream works by address.
- **Blink cameras** show their latest photo, with buttons for live view, a new photo and the last clip. Live view stops after 90 seconds to save battery.
- **Shortcuts** open your other self-hosted apps and show whether each one is responding. The first time it starts, Porchlight looks at which ports are in use on the server and makes a shortcut for each web app it finds.
- **Minecraft servers** on ports 25565 to 25600 are found automatically, with who's online and a warning when one stops responding.
- **Server stats** cover processor, memory, drives, network, temperature (where there's a sensor) and uptime.

## Make it yours

- **Customize** lets you drag sections into any order, rename them, hide them, put two side by side, and add your own camera sections.
- **Settings > Cameras** is where you connect each brand, choose its section, reorder cameras or hide them.
- **Settings > Theme** has seven color themes, light and dark modes, any highlight color, corner styles and camera sizes.
- **Settings > Stats** has four styles (bars, rings, big numbers and graphs) and lets you choose which stats appear.
- **Settings > General** changes the dashboard's name and password.

Changes are saved on the server, so everyone using the dashboard sees the same layout.

## Install

You need an Ubuntu or Debian server with Docker Compose.

```
git clone <this repository's address>
cd porchlight
sudo bash install.sh
```

The installer asks for a dashboard password, then prints the address to open. Run it again after `git pull` to update. Run `sudo bash install.sh remove` to take it off; your settings are kept.

## Add cameras

Open **Settings > Cameras** and pick your brand.

- **Tapo:** create a Camera Account in the Tapo app under the camera's Advanced Settings, then enter that login. Most battery-powered Tapo models can't stream this way.
- **Other local cameras:** turn on RTSP in the camera's settings, pick its brand and enter its login.
- **Blink:** sign in and enter the code Blink sends you.

## How it works

One Python container serves the page and relays video. For each camera being watched, it runs a single ffmpeg process that repackages the video without re-encoding it, and shares it with every open browser over a WebSocket. The process stops when nobody is watching.

## Security

- Every page and video stream requires signing in.
- The dashboard password is stored as a salted scrypt hash.
- Sign-in cookies are signed, HttpOnly and expire after 90 days. Changing the password signs everyone out.
- Sign-in attempts are limited per address.
- Requests from other websites are rejected.
- The container runs as a non-root user with a read-only filesystem and no Linux capabilities.
- If ufw is on, the installer opens the port only to the home network and Tailscale.

Things to know:

- Camera logins and the Blink sign-in token are stored unencrypted in the data folder, which only the container's user and root can read. The Blink password is not stored.
- The page is plain HTTP. Don't forward its port to the internet. Use a VPN such as Tailscale to reach it from outside.

## Limits

- Blink has no official API. This uses the unofficial [blinkpy](https://github.com/fronzbot/blinkpy) library, which can break when Blink changes something.
- Live video on an iPhone needs iOS 17.1 or newer.
- Ring and Arlo aren't supported. They need unofficial cloud connections, which haven't been built or tested here.
- Blink sign-in and photos have been used with real cameras. Local cameras have so far only been tested with simulated ones.

## License

MIT. Not affiliated with Blink, Amazon, Tapo or TP-Link.
