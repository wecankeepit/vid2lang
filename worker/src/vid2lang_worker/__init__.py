"""vid2lang's local worker daemon.

The browser cannot run yt-dlp or write to disk, and YouTube blocks media and caption
downloads from datacenter IPs, so everything heavy happens here. Firestore is the only
channel between the web app and this process: it is the queue, and it is the status channel.
"""

__version__ = "0.1.0"
