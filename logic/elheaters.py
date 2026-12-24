#!/usr/bin/env python


import os
import json
import time
from datetime import datetime
from queue import Queue, Empty
import sys
import paho.mqtt.client as mqtt 
import warnings
from setup import *


warnings.filterwarnings("ignore", category=DeprecationWarning)

disconnectedts = 0
maxConsumption = -15000
hysteresis = 200
lastAction = int(time.time())
tzOffset = 7200
relay1 = 'boilerroom'

def publishError(category, code, description):
    now = int(time.time())

    jsonRec = {
        "id"      :      "error",
        "dev"     :      "elheaters",
        "ts"      :      now,
        "category":      category,
        "code"    :      code,
        "description" :  description
    }
    topic = mqtt_broker.topic_prefix + "/error/elheaters" 
    try:
        client.publish(topic, json.dumps(jsonRec), qos=0, retain=True)
    except:
        print(datetime.utcnow(), "mqtt publish of error failed")


def publishAlarm(state, dev, description):
    now = int(time.time())

    jsonRec = {
        "id"      :      "alarm",
        "dev"     :      dev,
        "source"  :      "elheaters",
        "ts"      :      now,
        "state"   :      state,
        "description" :  description
    }
    topic = mqtt_broker.topic_prefix + "/elheaters/alarm/" + dev
    try:
        client.publish(topic, json.dumps(jsonRec), qos=0, retain=True)
    except:
        print(datetime.utcnow(), "mqtt publish of error failed")

def getCurrQuart():
    now = int(time.time())
    now = int(now / 900) * 900 # round timestamp to last quart
    return datetime.utcfromtimestamp(now).strftime("%H%M")


class PriceRec:
    def __init__(self):
        self.price = 0
        self.avgprice = 0
        self.notax = 0
        self.rank = 0
        self.state = 'normal'
        self.day = ''

    def fromJson(self, jsonRec):
        self.price = jsonRec['price']
        self.avgprice = jsonRec['avgprice']
        self.notax = jsonRec['notax']
        self.rank = jsonRec['rank']
        self.state = jsonRec['pricestate']
        self.day = jsonRec['day']
        self.quartstr = jsonRec['quart']

class Prices:
    def __init__(self):
        self.prices = []

    def addQuart(self, data):
        newQuart = PriceRec()
        newQuart.fromJson(data)

        if len(self.prices) > 0:
            for key, quart in enumerate(self.prices):
                if quart.quartstr == data['quart']:
                    self.prices[key] = newQuart
                    print(datetime.utcnow(),"updated quart", data['quart'])
                    return
        self.prices.append(newQuart)

    def showPrices(self):
        for key, quart in enumerate(self.prices):
            print(key, quart.quartstr, quart.price, quart.avgprice)

    def getCurrentRank(self):
        currQuart = getCurrQuart()
        for quart in self.prices:
            if quart.quartstr == currQuart:
                return quart.rank
        return 96 # max number of quarts in a day

    # future prices until end of this day
    def showFuture(self):
        currQuart = getCurrQuart()
        print("currquart=", currQuart)
        for key, quart in enumerate(self.prices):
            if quart.quartstr > currQuart:
                print(key, quart.rank, quart.quartstr, quart.price, quart.avgprice)

    # get amount of future prices under certain rank
    def cntFutureByRank(self, limit):
        currQuart = getCurrQuart()
        cnt = 0
        for quart in self.prices:
            if quart.quartstr > currQuart and quart.rank <= limit:
                cnt += 1
        return cnt

class Electricity:
    def __init__(self, defaultConsumption):
        self.errReported = False
        self.receivedTs = int(time.time())
        self.defConsumption = defaultConsumption
        self.currentconsumption = defaultConsumption
        self.avgconsumption = defaultConsumption
        self.W15min = 0
        self.quart  = 0

    def setValues(self, currentconsumption, avgconsumption, W15min, secquart, ts):
        self.receivedTs = ts
        self.currentconsumption = currentconsumption
        self.avgconsumption = avgconsumption
        self.W15min = W15min
        self.secquart  = secquart # how many seconds has passed is this quart

    def verify(self, now):
        sampleDiff = int(now - self.receivedTs)
        if sampleDiff > 300:
            if self.errReported == False:
                print("Is electricity consumption reader down. It is", sampleDiff, "seconds since last sample.")
                publishError("elconsumption", 3005, "elconsumption reader fault.")
                self.currentconsumption = self.defConsumption
                self.avgconsumption = self.defConsumption
                self.errReported = True
        else:
            if self.errReported:
                publishError("elconsumption", 3006, "elconsumption reader is OK.")
            self.errReported = False

class heater:
    def __init__(self, name, relayname, relay, power, demand, priority):
        self.name = name
        self.relayname = relayname
        self.relay = relay
        self.power = power
        self.demand = demand # how many seconds is needed to be on during the day.
        self.priority = priority
        self.heated = 0      # how many seconds are heated, without interrupt.
        self.changets = int(time.time())
        self.pendingTs = self.changets
        self.state = False
        self.pendingState = False # Is the state in pending: relay on / off
        self.faultstate = False
        self.changePending = False # are we waiting relay to change its state
        self.neededRank = demand / 900 # heater should be put on, when pricerank is lower than this


    def publishState(self, now):
        msg = {
            'id'         : 'heatstate',
            'name'       : self.name,
            'state'      : self.state,
            'heated'     : int(100 * self.heated / self.demand),
            'statetime'  : now - self.changets,
            'ts'         : now
        }
        topic = mqtt_broker.topic_prefix + "/heatstate/" + self.name
        client.publish(topic,json.dumps(msg), qos=0, retain=True)


    def setInitialHeated(self):
        if self.heated == 0:
            now = int(time.time()) + tzOffset
            daySeconds = int(now / 86400) * 86400 # seconds when day has just changed
            secondsPassed = now - daySeconds
            self.heated = int((self.demand / 86400) * secondsPassed)


    # changed is used when we receive a message from relay. NOT in anywhere else
    def _changed(self, newState):
        now = int(time.time())

        if self.changePending:
            if newState == self.pendingState:
                print(datetime.utcnow(),'relay', self.name, 'resetting changePending.')
            publishAlarm(False, self.name, "relay " + self.name + " is OK.")
            self.changePending = False

        # heating has been on, and now it was taken off
        if self.state == True and newState == False:
            self.heated += now - self.changets
            print(datetime.utcnow(), self.name, "has been on", self.heated, "seconds")

        if self.state != newState:
            self.state = newState
            self.publishState(now)
            self.changets = now


    # reset should be done just after the day has changed.
    def reset(self):
        if self.state:
            self.change(False)
            self.changets = int(time.time())
        self.heated = 0

    def refreshCounters(self):
        if self.state == True:
            now = int(time.time())
            self.heated += now - self.changets
        if self.heated == 0:
            return 0
        return int(100 * self.heated / self.demand)

    def verify(self):
        now = int(time.time())
        pendingOnTime = now - self.pendingTs

        if self.changePending and pendingOnTime > 120:
            print(datetime.utcnow(), self.name, "faultstate is reseted")
            self.changePending = False
            self.faultstate = False
            return

        if self.changePending and pendingOnTime > 5:
            print(datetime.utcnow(), self.name, "pendingstate has been on", pendingOnTime, "seconds")
            self.faultstate = True


    def change(self, newState):
        if self.state == newState:
            return

        now = int(time.time())
        diff = now - self.pendingTs

        if self.changePending:
            if diff < 5:
                 if self.pendingState == newState:
                    return # dont send if prev send is not acknowledged
            else:
                print(datetime.utcnow(),'relay', self.name, 'is not replying')

        diff = now - self.changets
        if diff < 3: 
            return # in case of bug, prevent relay glitches

        self.pendingState = newState
        relaymsg = {
            'id': 'relay',
            'contact': self.relay,
            'duration': now - self.changets,
            'state': newState
        }
        setrelaytopic = mqtt_broker.topic_prefix + "/relay/" + self.relayname + "/setstate"
        self.changePending = True
        self.pendingTs = now
        client.publish(setrelaytopic,json.dumps(relaymsg), qos=1, retain=True)
        print(datetime.utcnow(), setrelaytopic, json.dumps(relaymsg))


class Heaters:
    def __init__(self, heaters):
        self.relays = heaters

    def show(self, rank):
        print(datetime.utcnow(),"current rank=", rank)
        print(datetime.utcnow(),"-----------------------------")
        for relay in self.relays:
            if relay.power > 0:
                if relay.heated > 0:
                    percentage = int(100 * relay.heated / relay.demand)
                else:
                    percentage = 0
                print(datetime.utcnow(),relay.name, relay.power, relay.state, relay.neededRank, percentage)
                relay.publishState(int(time.time()))
                time.sleep(0.05)
        print(datetime.utcnow(),"-----------------------------")

    def publishSetup(self):
        retArr = []

        for relay in self.relays:
            if relay.power > 0:
                retItem = {
                    'name':  relay.name,
                    'power': relay.power,
                    'demand': int(relay.demand / 900),
                    'priority': relay.priority
                }
                retArr.append(retItem)

        setupMsg = {
            'id'    : 'heaters',
            'count' : len(self.relays) -1,
            'ts'    : int(time.time()),
            'items' : retArr
        }
        topic = mqtt_broker.topic_prefix + "/setup"
        client.publish(topic,json.dumps(setupMsg), qos=0, retain=True)


    def changedByNumber(self, number, state):
        for relay in self.relays:
            if relay.relay == number and relay.power != 0:
                print(datetime.utcnow(), "received relay msg, setting", relay.name, "to", state)
                relay._changed(state)

    def setInitialHeated(self):
        for relay in self.relays:
            if relay.power > 0:
                relay.setInitialHeated()

    def verify(self):
        for relay in self.relays:
            relay.verify()

    def reset(self):
        print(datetime.utcnow(), "resetting daily counters")
        for relay in self.relays:
            relay.reset()

    def setAlarms(self, state):
        for relay in self.relays:
            publishAlarm(state, relay.name, "Alarm reset.")

    def refreshCounters(self):
        amount = len(self.relays) -1
        sum = 0
        for relay in self.relays:
            sum += relay.refreshCounters()
        if sum == 0:
            return 0
        return int(sum / amount)


    def getSmallestOnTime(self, rank):
        smallestTime = 100
        ret = self.relays[0]
        found = False

        for prio in range(1,3): # always checks the smallest prio relays first, without comparing percent to others
            for relay in self.relays:
                if relay.priority == prio:
                    percent = int(100 * relay.heated / relay.demand)
                    if percent < smallestTime and percent < 100 and relay.state == False and rank <= relay.neededRank and relay.faultstate == False:
                        smallestTime = percent
                        ret = relay
                        found = True
            if found: # break the prio loop
                print(datetime.utcnow(), "----> smallest found is", ret.name)
                break
        return ret


    def getBiggestOnTime(self):
        biggestTime = 0
        ret = self.relays[0]
        found = False

        for prio in range(3,0,-1): # checks biggest priorities first, when taking relays off
            for relay in self.relays:
                if relay.priority == prio:
                    percent = 100 * relay.heated / relay.demand
                    if percent >= biggestTime and relay.state == True:
                        biggestTime = percent
                        ret = relay
                        found = True
            if found:
                print(datetime.utcnow(), "----> biggest found is", ret.name)
                break
        return ret

    def dropHeatingCompleted(self):
        ret = False

        for relay in self.relays:
            if relay.heated >= relay.demand and relay.state == True:
                relay.change(False)
                ret = True
        return ret # True if at least one was dropped.

    def dropOverPriced(self, rank):
        for relay in self.relays:
            if relay.neededRank < rank and relay.state == True:
                relay.change(False)
                time.sleep(0.04)

    def startHeating(self, rank, elreserve):
        relay = self.getSmallestOnTime(rank)
        if relay.power != 0:
            if relay.power < elreserve:
                relay.change(True)
            else:
                print(datetime.utcnow(), "NOT turning", relay.name, "on because too big power", relay.power, "vs reserve:", elreserve )

    def stopHeating(self):
        relay = self.getBiggestOnTime()
        if relay.power != 0:
            print(datetime.utcnow(), "turning", relay.name, "off")
            relay.change(False)


electricity = Electricity(-5000)
prices = Prices()
heaters = Heaters([heater('tyhja',   relay1, 0, 0,    0,       10),
                   heater('olohuone',relay1, 0, 2000, 8 * 3600, 2),
                   heater('eteinen', relay1, 1, 1500, 8 * 3600, 2),
                   heater('keittio', relay1, 2, 1500, 8 * 3600, 2),
                   heater('varaaja', relay1, 3, 3000, 5 * 3600, 1)
                  ])


def balancer():
    global maxConsumption, hysteresis

    # TODO: Add here heater stop, which has been on over 30 minutes, and its percentage
    #       is high, compared to others. If it is dropped, you can take its power
    #       out from electricity.avgconsumption.
    if electricity.avgconsumption > maxConsumption:
        elreserve = electricity.avgconsumption - maxConsumption
        heaters.startHeating(prices.getCurrentRank(), elreserve + hysteresis)
    else:
        if heaters.dropHeatingCompleted() == False:
            print(datetime.utcnow(),"too much load, turning something off")
            heaters.stopHeating()
        else:
            print(datetime.utcnow(),"at least one heater was turned off, because fully heated.")

def isNewDay():
    now = int(time.time()) + tzOffset
    dayBeginTs = int(now / 86400) * 86400

    diff = now - dayBeginTs
    print(datetime.utcnow(),"now this day is", diff, "seconds old")
    if diff < 60:
        return True
    return False


def processData(msg):
    global lastAction, tzOffset

    arr = msg.topic.split("/")
    lastitem = arr[len(arr)-1] 

    data = json.loads(msg.payload)
    if not (data.get('id') is None):
        id = data['id']

        if id == 'elprice':
            prices.addQuart(data)
            if lastitem != 'currentquart': # we got a specific price. these come in batches.
                return
            else:
                if isNewDay():
                    heaters.reset()
                else:
                    heaters.dropOverPriced(prices.getCurrentRank()) # called after quart changes

        elif id == "relay":
            contact = int(data['contact'])
            # we come here atleast when somebody clicks relay states from
            # the relay buttons or from the cloud.
            heaters.changedByNumber(contact, data['state'])
            return


        elif id == "elproduction" and data['phase'] == 'all':
            electricity.setValues(int(data['power']), int(data['poweravg']), float(data['W15min']), int(data['seconds']), int(data['ts']))

        elif id == "tzoffset":
            tzOffset = int(data['value'])
            heaters.setInitialHeated()

      
        now = int(time.time()) # prevent too many actions in tight interval to save relays
        if (now - lastAction) > 5:
            balancer()
            heaters.show(prices.getCurrentRank())
            lastAction = now


def on_message(client, userdata, message):
    msgqueue.put(message)


def on_connect(client, userdata, flags, rc):
    global mqtt_broker, disconnectedts

    if rc == 0:
        heaters.setAlarms(False)
        topics = [(mqtt_broker.topic_prefix + "/tzoffset", 0),
                  (mqtt_broker.topic_prefix + "/elprice/#", 0),
                  (mqtt_broker.topic_prefix + "/relay/+/" + relay1 + "/state", 0),
                  (mqtt_broker.topic_prefix + "/phase/all/elproduction", 0)]
        client.subscribe(topics)

        heaters.publishSetup()
        if disconnectedts != 0:
            offlinetime = now - disconnectedts
            publishError("comm", 3030, "reconnected, offlinetime was " + str(offlinetime) + " sec")
    else:
        print(datetime.utcnow(),"connection failed, rc=",rc)
    disconnectedts = 0

def on_disconnect(client, userdata, rc):
    global disconnectedts
    print(datetime.utcnow(),"disconnected, rc=", rc)
    disconnectedts = int(time.time())



msgqueue = Queue(maxsize=10)


client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, "heaters" + str(os.getpid()))
client.on_connect = on_connect
client.on_message = on_message

client.on_disconnect = on_disconnect
client.connect(mqtt_broker.address,port = mqtt_broker.port, keepalive=60) 
print(datetime.utcnow(), "Start")
client.loop_start()

while True:
    try:
        data = msgqueue.get(block=True, timeout=150)
        if data.payload is None:
            continue
        processData(data)

    except KeyboardInterrupt:
        client.disconnect()
        exit(0)

    except json.decoder.JSONDecodeError as e:
        print(datetime.utcnow(), "json:", e)
        print(datetime.utcnow(), data)

    except Empty: # timeout
        heaters.refreshCounters()
        balancer()
        heaters.verify()

    except:
        raise
