# VHS tape for the 30-second Wise Memory terminal demo.
# Run from the repository root:
#   vhs scripts/demo.tape

Output "site/assets/demo.gif"

Set Shell "bash"
Set FontSize 14
Set Width 1200
Set Height 700
Set Padding 20
Set Framerate 24
Set Theme "Catppuccin Mocha"
Set TypingSpeed 35ms

Hide
Type "export PS1='$ '"
Enter
Type "clear"
Enter
Show

Type "bash scripts/demo.sh"
Enter
Sleep 26s
