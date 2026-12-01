# IPTV Tuner proxy for Plex/Jellyfin

* Emulates an HDHR to proxy IPTV for Plex. 
* Provides M3U/XMLTV for Jellyfin.
* Filters and renames channels to match what the Plex EPG is expecting.
* Automerges lineups from multiple providers.
* When a channel is requested, refreshes the status of all accounts and chooses the best available.
  
<img width="689" height="427" alt="image" src="https://github.com/user-attachments/assets/5549a052-768b-49bf-9997-609fa6908e33" />
<img width="712" height="400" alt="image" src="https://github.com/user-attachments/assets/f0d5ccb7-e559-42fa-927c-69e42ba35f1f" />

# Getting started
A `docker-compose.yaml` and `Dockerfile` to build/run a tuner container is included. Make sure you set `SERVER_IP` in `docker-compose.yaml`. Visit `http://SERVER_IP:SERVER_PORT/` for the web UI. On the sources tab is an import field. Paste xtream codes as `URL USERNAME PASSWORD` or a URL and hit 'Add account' to import it.

To add the tuner to Plex you need to manually enter the `SERVER_IP:SERVER_PORT` and it should appear. When you rescan channels in Plex it refreshes accounts and fetches lineups. Once you have the group and channel name filters set properly Plex should be able to map most of them to one of your local cable/satellite provider lineups. Any manual mappings you do should stick even if you change IPTV providers, as long as you adjust the filters.

If you are using Jellyfin or another IPTV player, use the M3U and XMLTV links on the status tab. XMLTV is fetched from all sources and filtered to only channels in the lineup.

# Building the lineup
At the bottom of the lineup tab are the groups provided by each source. `+` will create a filter to add a group, and `=` will create filter to rename a group. Hid `add` to save the filter. Next to each source is a button to view the source lineup. The `+` next to a stream will create a filter to add that stream.

Once the lineup is built, the `-` button will create a filter to exclude a stream and the `=` button will create a filter to rename a stream.

All match patterns and replace strings are by default uppercased. This generally makes filtering and merging easier but limits what regexes you can use. Set `UPPER` to 0 in config to disable uppercasing.

## Filters

`group_rename:` regex patterns to strip or replace in group names. `pattern=string` will replace pattern with string. This is applied before group selection.

`groups:` regex patterns of groups to match. All streams in a group will be selected. A dropdown list of all groups is available.
 
`streams:` regex patterns of streams to add if match.\
`streams_exclude:` will remove streams if match.

`rename:` regex patterns to strip or replace in stream names. `pattern=string` will replace pattern with string. This is applied after stream selection.

`replace:` replace any streams with the same name if a stream matching name+`pattern` exists.\
Example: `UHD$` will turn 'ABC UHD' into 'ABC', removing any streams named 'ABC', but only if 'ABC UHD' exists. `^FHD: ` will do the same for 'FHD: ' at the start of the name.

`map:` To override the EPG ID for a channel, specify `NAME=epg_id`. This is a bidirectional mapping: all channels with `NAME` will be mapped to `epg_id` and all channels with `epgid` will be renamed to `NAME`. The `=` button next to the EPG IDs in the lineup will create a mapping.

`order:` order the groups in the lineup. Groups matching the first pattern will be followed by groups matching the next and so on. Groups that do not match any pattern will be placed last.

## Automapping
Channels from each source will be merged into a single lineup by combining channels with the same name or same EPG ID. Matching names take priority over EPG IDs. To disable matching by EPG ID, set `AUTO_MAP=0`

The characters before each stream link in the lineup represent the source(s) providing that channel, and the associated EPG ID follows the channel name. 

To filter the lineup to only channels with EPG data, set `MIN_SOURCES` to the minimum number of EPG sources a channel must have to be in the lineup.

# Caching
The tuner can cache accounts, lineups, and xmltv data to reduce how often it has to hit the API endpoints of the sources. A refresh will occur when the cache expires, when the Rescan button is pressed, or Plex requests a channel scan. XMLTV cache will be cleared when lineups are refreshed, but XMLTV is not fetched from the source until requested by the client. 

Account caching is disabled by default, but should be enabled if you have multiple accounts per source to avoid potentially being banned. To enable caching, set `CACHE` to a nonzero number of seconds 

Lineups and XMLTV are by default cached for 24 hours (86400 seconds). To change this set `LINEUP_CACHE`. 0 disables lineup and XMLTV caching.

# Source selection
The priority for each source defaults to 0. Lower number is higher priority and will be preferred unless all accounts for that source are full. If a stream failure occurs and account caching is enabled the failing source can be deprioritized until refresh. To enable set `AUTO_PRI` to 1 or higher to adjust more.

If you have a large number of accounts for a source, you may not want to probe all of them on every rescan. Set `CHECK` field per source to a nonzero number to randomly select at most this many accounts per source.

# Command line and options
`app/tuner.py config_file`

Options can set on the config tab or environment. A JSON editor button will open a tab to directly edit the config.

`SERVER_IP` and `SERVER_PORT` to set listening IP and port. Defaults to localhost:5004\
`SERVER_LISTEN_IP` override SERVER_IP when binding listener. Set to 0.0.0.0 for all addresses.\
`DIRECT=1` will bypass ffmpeg remuxing and redirect clients to the stream URL.\
`RETRY=1` will keep client connected on stream failure while retrying sources. May cause stream glitches.\
`TUNER_COUNT=<n>` set the number of tuners reported to Plex.\
`CACHE=<seconds>` cache account status for the specified number of seconds.\
`LINEUP_CACHE=<seconds>` cache lineup and XMLTV for the specified number of seconds. Defualt 86400.\
`AUTO_MAP=0` disable automapping of channels across source lineups by EPG ID.\
`AUTO_RENAME=n` enable automatic rename
to strip common prefixes/suffixes from channel names. 0 will disable, 1 requires all names match, 2 requires 1/2 of names match, etc.\
`AUTO_PRI=1` enable auto priority adjust of source on stream failure.\
`MIN_SOURCES=<n>` require a channel have a minimum number of sources to be included in the lineup. 1 will require channels have EPG IDs. Also sets minimum required sources to cache lineup.\
`TIMEOUT=<seconds>` set a timeout on refreshing each account and lineup.\
`DELAY=<seconds>` add a delay between refreshing each account.\
`UPPER=0` disable uppercasing of group and channel names.\
`LOGLEVEL=<level>` set the logging level. 10=debug, 20=info, 30=warning, 40=error.\
`LOGDEPTH=<n>` retain `n` messages in log queue.\
`VERBOSE=1` log all requests.\
`FORMAT=<string>` URL format for requesting a stream from the source. %s substitutions will be host, port, username, passsword, stream ID.\
`CMD=` will override the command used to fetch and remux the stream. Whatever you use should accept a stream URL as `%s` and pipe to STDOUT.
