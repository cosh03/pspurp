extends Sprite2D

const SPEED := 120.0


func _ready() -> void:
	get_parent().say("ready player")


func _process(delta: float) -> void:
	var d := Input.get_axis("move_left", "move_right")
	if Input.is_action_pressed("ui_left"):
		d -= 1.0
	position.x += d * SPEED * delta
	flip_h = d < 0.0
	var f := Engine.get_process_frames()
	if f % 30 == 0:
		get_parent().say("pos %d" % int(position.x))


func _input(event: InputEvent) -> void:
	if event.is_action_pressed("jump"):
		get_parent().jump()
	elif event is InputEventKey and event.pressed and not event.echo:
		get_parent().say("key %s" % OS.get_keycode_string(event.keycode))
