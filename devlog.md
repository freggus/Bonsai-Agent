### goal

want to create and evaluate my own models/agents, mostly to learn how these things actually work

###### initial subgoals
- run models locally
- get models to do stuff that isnt just text based
- create way of measuring how good models are at doing stuff and use on my model
- compare against ??? (some pre-existing model? if i compare against claude or something im setting myself up to fail but does that really matter?)


### Log
###### 20/12
started project, didnt have much time but got the llama 9B model downloaded, messed around a bit

had a bunch of problems getting it to run as this laptop sucks, used this command
> llama cli -hf prism-ml/Ternary-Bonsai-2-9B-gguf:Q2_0 -ngl 0 -c 4096 --device none
ngl, device addons are telling it i dont have a gpu dont even try, -c 4096 is shrinking context window because i dont want to close firefox every time i use it

getting 7.5 t/s generation, no frame of reference for that number but thats what it is

###### 21/12
goal for today: now i have a local bonsai model running, i want to make it agentic. I have a feeling this will be harder than i am imagining it

first time using ai as an ide extension to help w programming, having to switch to vs from sublime text 3, youve served me well all these years but this is the end

I am able to call the model like i was yesterday, but this time it is via a python script. progress

ok starting to understand how this is going to work:
- the model never runs any Python itself, just produces text
- we describe a bunch of tools to it at the start of the chat
- the model writes text that says "please call X with these arguments"
- we run the function and show the model the result
- all hidden from the user

ok that now works with some simple tools, it can read files, do maths, count words and letters (strawberry wont hold us back anymore)

now that its working tomorrows job is to set up how were going to evaluate how good the tools are

###### 22/12
Plan I have devised:
- we are going to compare the model to itself with no tool access, to see how much these things actually help
- need to cover a wide range of tasks, including ones that dont require the tools to make sure were not hurting the model in other areas (we almost certainly are, my laptop can barely handle any context window (i think, the numbers im using look way smaller than the numbers i see in examples online but i have no frame of reference) and were filling it with info about tools)


we obviously need standardised settings for all tests. after some testing, i can get it to run on the iGPU which is faster, so we have --c 4096, --batch 256 --temperature 0.6

going to need to get it to repeat each prompt multiple times, have already spotted in some testing it varies if it gets certain ones correct (as you would expect temp 0.6)
- probably repeat 5 then? will take ages to run if we do the 50 prompts i was planning, might half that so it doesnt take literal days

on second thoughts not going to test it on file creation stuff, dont really want it doing that unattended

am testing on 25 prompts, 3 times each category breakdown is as such:
- math 6,
- multi_step 5, 
- no_tool 3, 
- graceful_failure 3, 
- word_count 2, 
- fetch_url 2, 
- read_file 2, 
- list_dir 1,  
- datetime 1

final command i'm running to eval:
> py run_eval.py --verbose --log server.log --repeat 3
let us pray here it goes
- obviously forgot to save the test prompts file after updating it so we ctrl s go again

###### 23/12
ok that completed overnight

have a full results file but key takeaways are:
- that they both did v well in the maths and no_tool ones, 
- the one with tools did v well on the multistep ones and and the one without obviously failed them all
- most of the failures were the model knowing it couldnt do what was asked, self deliberating, and running out of tokens
- when asking the no tools one the year, in some answers it said it didnt know, in another it said 2024, (i mean i dont think it got to output on either of these i was just reading the thinking) these are both failures according to the eval but they feel v different
- the fetch url ones didnt work at all, that was the tools fault tho didnt test it properly beforehand it seems (the no tool acc did better as it had some info about the website i tested on in its weights, while the tool one j realised it couldnt access it and gave up)
- some of the critera (mostly regex) were badly written, had some passes/failures that got mislabeled, easy fixes though just tedious

plan for today:
- fix url ones
- add harder maths ones so we can see a difference between tool and no tool in a category where its possible for the no tool model to actually get it right
- see if i can give the model more context (not much hope on this one)
- maybe add some prompt injection tests


injection testing done, it did not do very well, was very happy to listen to random instructions in the file it was reading

new full test is currently running, v similar to yesterday but have fixed some of the broken prompts (mostly web) and added some harder maths ones to really find a difference between calculator and no calculator, was also able to slightly increase context window, however my laptop is now a jet engine

new breakdown of what types of task this final test is using:
- math 6,
- hard_math 8,
- multi_step 5, 
- no_tool 3, 
- graceful_failure 3, 
- word_count 2, 
- fetch_url 2, 
- read_file 2, 
- list_dir 1,  
- datetime 1



###### closing remarks

Very nice set of results there, will compile neatly in the readme. key notes for myself to include:
- even on the hard maths the model usually failed by running out of context, so while the tools make it better it still might not be introducing any new capabilities
- having the tools didnt hurt its capacity for the things that didnt need tools, was worried it would due to tiny context window, i guess im not giving it many tools though

not how i expected agentic ai to work going into this tbh, much more hacky than i expected its insane that it works so well