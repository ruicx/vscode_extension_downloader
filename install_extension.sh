#!/bin/bash

for ext in *.vsix; do code --install-extension "$ext"; done
