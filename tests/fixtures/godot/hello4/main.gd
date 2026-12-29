extends Node2D
# hello4 golden-shot test: lifecycle, Timer, Tween, AnimationPlayer, input. Every test line starts with "@<frame> ".

var ticks := 0
var jumps := 0
@onready var score: Label = $HUD/Score
@onready var info: Label = $HUD/Info
@onready var player: Sprite2D = $Player


func say(s: String) -> void:
	print("@%d %s" % [Engine.get_process_frames(), s])


func _enter_tree() -> void:
	say("enter_tree main")


func _ready() -> void:
	say("ready main children=%d" % get_child_count())
	var tw := create_tween().set_loops()
	tw.tween_property($Icon, "position:y", 60.0, 1.0).set_trans(Tween.TRANS_SINE).set_ease(Tween.EASE_IN_OUT)
	tw.tween_property($Icon, "position:y", 20.0, 1.0).set_trans(Tween.TRANS_SINE).set_ease(Tween.EASE_IN_OUT)


func _on_ticker_timeout() -> void:
	ticks += 1
	score.text = "Ticks: %d" % ticks
	if ticks % 2 == 0:
		say("timer %d" % ticks)


func jump() -> void:
	jumps += 1
	info.text = "jumps %d" % jumps
	say("jump %d x=%d" % [jumps, int(player.position.x)])
	$Flash.play("flash")
	var tw := create_tween()
	tw.tween_property(player, "scale", Vector2(2, 2), 0.2)
	tw.tween_property(player, "scale", Vector2(1, 1), 0.2).set_trans(Tween.TRANS_BACK).set_ease(Tween.EASE_OUT)
	tw.finished.connect(func(): say("tween_done %d" % jumps))


func _on_flash_finished(anim_name: StringName) -> void:
	say("flash_done %s" % anim_name)
