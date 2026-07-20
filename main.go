package main

import (
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"os/exec"
	"slices"
	"strings"
	"time"

	"github.com/joho/godotenv"
	"github.com/slack-go/slack"
	"github.com/slack-go/slack/slackevents"
)

type DM struct {
	Channel           string
	latestMessageTime time.Time
}

type thread struct {
	channeliD         string
	latestMessageTime time.Time
}

type printedUser struct {
	name            string
	latestPrintTime time.Time
}

var DMs []DM
var threads []thread
var printedUsers []printedUser

func main() {

	// Load enviroment variables(gets .env by default)
	err := godotenv.Load()
	if err != nil {
		log.Fatal("Failed to load env variables: ", err)
	}

	// Load SLACK_BOT_SIGNING_SECRET and create a slack client with the provided token
	signingSecret := os.Getenv("SLACK_BOT_SIGNING_SECRET")
	slackApi := slack.New(os.Getenv("BOT_TOKEN"))

	// Start http server
	mux := http.NewServeMux()

	// Handle incoming events
	mux.HandleFunc("/slackEvents", func(w http.ResponseWriter, r *http.Request) {
		r.Body = http.MaxBytesReader(w, r.Body, 2048*1024)
		body, err := io.ReadAll(r.Body)
		if err != nil {
			w.WriteHeader(http.StatusBadRequest)
			return
		}

		// Verify that the event comes from Slack
		secretsVerifier, err := slack.NewSecretsVerifier(r.Header, signingSecret)
		if err != nil {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		if _, err := secretsVerifier.Write(body); err != nil {
			w.WriteHeader(http.StatusInternalServerError)
			return
		}
		if err := secretsVerifier.Ensure(); err != nil {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}

		eventsAPIEvent, err := slackevents.ParseEvent(json.RawMessage(body), slackevents.OptionNoVerifyToken())
		if err != nil {
			w.WriteHeader(http.StatusBadRequest)
			return
		}

		switch eventsAPIEvent.Type {
		case slackevents.URLVerification:
			// Slack sends a challenge to test the endpoint, so we respond to it
			var challenge *slackevents.ChallengeResponse
			err := json.Unmarshal([]byte(body), &challenge)
			if err != nil {
				w.WriteHeader(http.StatusInternalServerError)
				return
			}
			fmt.Println(challenge)
			w.Header().Set("Content-Type", "text")
			w.Write([]byte(challenge.Challenge))
			return
		case slackevents.CallbackEvent:
			w.WriteHeader(http.StatusOK)

			// async func so slack stops disabling events.
			go func() {
				innerEvent := eventsAPIEvent.InnerEvent

				if innerEvent.Type == "message" {
					ev, ok := innerEvent.Data.(*slackevents.MessageEvent)
					if ok == false {
						fmt.Println("Unable to set ev")
						return
					}

					if ev.Message.SubType == "" || ev.Message.SubType == "file_share" || ev.Message.SubType == "bot_message" {
						switch ev.ChannelType {
						case "im", "imp":
							index := slices.IndexFunc(DMs, func(dm DM) bool {
								return dm.Channel == ev.Channel
							})
							if ev.User != "U0B5ZBRJTL4" && index == -1 {
								sendToPrinter(slackApi, 0, getName(ev.User, slackApi), ev.Text, "")

								var newDM DM
								newDM.Channel = ev.Channel
								newDM.latestMessageTime = time.Now()
								DMs = append(DMs, newDM)
							} else if ev.User != "U0B5ZBRJTL4" && DMs[index].latestMessageTime.Compare(time.Now().Add(-2*time.Minute)) < 0 {
								sendToPrinter(slackApi, 0, getName(ev.User, slackApi), ev.Text, "")
								DMs[index].latestMessageTime = time.Now()
							} else if ev.User != "U0B5ZBRJTL4" {
								DMs[index].latestMessageTime = time.Now()
							}
						case "channel", "group":
							if strings.Contains(ev.Text, "<@U0B5ZBRJTL4>") || strings.Contains(ev.Text, "@channel") { // Normal message
								sendToPrinter(slackApi, 1, getName(ev.User, slackApi), ev.Text, ev.Message.Channel)
							} else if ev.Message.ThreadTimestamp != "" { // Message inside a thread
								index := slices.IndexFunc(threads, func(thread thread) bool {
									return thread.channeliD == ev.Message.ThreadTimestamp
								})
								if index == -1 && ev.User == "U0B5ZBRJTL4" {
									var newThread thread
									newThread.channeliD = ev.Message.ThreadTimestamp
									// time is 0
									threads = append(threads, newThread)
								} else if ev.User != "U0B5ZBRJTL4" && index != -1 && threads[index].latestMessageTime.Compare(time.Now().Add(-2*time.Minute)) < 0 {
									sendToPrinter(slackApi, 2, getName(ev.User, slackApi), ev.Text, "")
									threads[index].latestMessageTime = time.Now()
								} else if ev.User != "U0B5ZBRJTL4" && index != -1 {
									threads[index].latestMessageTime = time.Now()
								}
							} else if ev.User == "U0B5ZBRJTL4" {
								var newThread thread
								newThread.channeliD = ev.Message.Timestamp
								// time is 0
								threads = append(threads, newThread)
							}
						}
					}
				}
			}()

			return
		default:
			fmt.Println("Unhandled event type: ", eventsAPIEvent.Type)
			w.WriteHeader(http.StatusOK)
			return
		}
	})

	fmt.Println("Server running on http://127.0.0.1:8081")
	err = http.ListenAndServe(":8081", mux)
	if err != nil {
		log.Fatal("Unable to start server: ", err)
	}
}

func getName(id string, slackApi *slack.Client) (name string) {
	userInfo, err := slackApi.GetUserInfo(id)
	if err != nil {
		fmt.Println("Unable to get user info")
		name = "unknown"
	} else {
		name = userInfo.Profile.DisplayName
		if name == "" {
			name = userInfo.RealName
		}
		if name == "" {
			name = userInfo.Name
		}
		if name == "" {
			name = "unknown"
		}
	}
	return name
}

// / messageTypes:
// 0 -> DM
// 1 -> mention
// 2 -> thread
func sendToPrinter(slackApi *slack.Client, messageType int, name string, messageText string, channelID string) {
	var textToPrint string
	switch messageType {
	case 0:
		textToPrint = "New DM from " + name + ":\n" + messageText
	case 1:
		channelInfo, err := slackApi.GetConversationInfo(&slack.GetConversationInfoInput{
			ChannelID: channelID,
		})
		if err != nil {
			fmt.Println("Unable to get channel name", err)
			return
		}
		textToPrint = name + " mentioned you in #" + channelInfo.Name + ":\n" + messageText
	case 2:
		textToPrint = name + " replied in a thread:\n" + messageText
	}

	index := slices.IndexFunc(printedUsers, func(printedUser printedUser) bool {
		return printedUser.name == name
	})
	if index == -1 {
		var newPrintedUser printedUser
		newPrintedUser.name = name
		newPrintedUser.latestPrintTime = time.Now()
		printedUsers = append(printedUsers, newPrintedUser)
	} else if printedUsers[index].latestPrintTime.Compare(time.Now().Add(-2*time.Minute)) >= 0 {
		fmt.Println("Rate limited print: ", textToPrint)
		printedUsers[index].latestPrintTime = time.Now()
		return
	} else {
		printedUsers[index].latestPrintTime = time.Now()
	}

	if len(textToPrint) > 500 {
		fmt.Println("Too long to print: ", textToPrint)
		textToPrint = textToPrint[:500] + "..."
	}

	fmt.Printf("Printing: %v\n", textToPrint)
	cmd := exec.Command("python3", "print.py", textToPrint, "4")
	output, err := cmd.Output()
	if err != nil {
		fmt.Println("Printing error: ", err)
		return
	}

	fmt.Println(string(output))
}
