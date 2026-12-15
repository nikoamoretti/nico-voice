"""What people say near the microphone. Shared by the unit tests and evals/live_e2e.py."""
COMMANDS = ["open Chrome", "open Slack", "open YouTube", "new tab", "pause the music", "how much battery is left", "turn it up", "hey can you open Spotify please", "make it quieter", "open WhatsApp", "open Obsidian", "open Notes", "switch to Cursor", "what time is it", "battery", "mute",
            "volume up", "turn the volume down", "take a screenshot", "go to github.com", "scroll down", "click Export", "close the New York Times tab"]
CHATTER = ["It's time to meet quick at the four four", "I was telling her that the battery in my car died yesterday", "we should open the window, it is hot in here",
           "so anyway he said he would call me back tomorrow", "the volume of that concert was crazy", "can you believe what happened on the news", "let me finish this email and then we can go",
           "stop it, that's not funny", "go home and get some sleep", "show me what you bought", "take care of yourself", "open it up and see what is inside",
           "what time are we leaving for the airport tomorrow", "I'll check the battery on the smoke detector", "play with the dog for a minute", "read me that last bit again",
           "can you turn the oven down please", "close the door when you leave", "she said yes", "okay", "thank you", "time"]

# Everyday talk that starts like a command. Text only: checked in the unit tests, not through the microphone path.
TRICKY = """open the door please|open your eyes|open the window|open up about it|open the box|open it|go to bed|go to the store|go to sleep now|go away
go ahead|go on|go back to what you said|go back home|play it again|play something nice|pause for a second|type of thing you would expect|type hello world
find me a restaurant|show me|show me the time of the meeting|set the table|set a timer for ten minutes|make it quick|make it up to her|turn left here|turn around
turn it off|close the window|close enough|new phone who dis|next time|next week maybe|skip it|undo it|what time works for you|what is the matter|what's up
how much is it|how much do I owe you|launch the product next week|switch to the other lane|focus on your work|visit your mother|read the news|lock the door
cancel the order|call me back|take a picture|take a screen break|power|safari was amazing|notes|open notes about that|open a bottle of wine|open mic night
open source|launch party|open season|open to ideas|open for business|go to hell|Yeah|hmm|so|you""".replace("\n", "|").split("|")
